"""Content sync task tests"""

import json
from datetime import timedelta
from types import SimpleNamespace

import factory
import pytest
import pytz
from celery.exceptions import Retry
from django.core.management import CommandError, call_command
from django.db.models.signals import post_save
from factory.django import mute_signals
from github.GithubException import RateLimitExceededException
from mitol.common.utils import now_in_utc
from pytest import fixture  # noqa: PT013
from requests import HTTPError
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout
from s3transfer.exceptions import S3CopyFailedError

from content_sync import api, tasks
from content_sync.apis.github import GithubApiWrapper
from content_sync.apis.gitlab import GitlabApiWrapper
from content_sync.backends.github import GithubBackend
from content_sync.backends.gitlab import GitlabBackend
from content_sync.constants import VERSION_DRAFT, VERSION_LIVE, WEBSITE_LISTING_DIRPATH
from content_sync.factories import ContentSyncStateFactory
from content_sync.models import ContentSyncState
from content_sync.pipelines.base import (
    BaseThemeAssetsPipeline,
    BaseUnpublishedSiteRemovalPipeline,
)
from main import features
from users.factories import UserFactory
from users.models import User
from websites.constants import (
    PUBLISH_STATUS_ABORTED,
    PUBLISH_STATUS_ERRORED,
    PUBLISH_STATUS_NOT_STARTED,
    PUBLISH_STATUS_STARTED,
    PUBLISH_STATUS_SUCCEEDED,
)
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
)
from websites.models import Website, WebsiteContent

pytestmark = pytest.mark.django_db

# pylint:disable=redefined-outer-name


@fixture
def api_mock(mocker, settings):
    """Return a mocked content_sync.tasks.api, and set the backend"""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.TestBackend"
    settings.CONTENT_SYNC_PIPELINE_BACKEND = "concourse"
    return mocker.patch("content_sync.tasks.api")


@fixture
def log_mock(mocker):
    """Return a mocked log object"""
    return mocker.patch("content_sync.tasks.log")


def test_sync_content(api_mock, log_mock):
    """Verify the sync_content task calls the corresponding API method"""
    sync_state = ContentSyncStateFactory.create()
    tasks.sync_content.delay(sync_state.id)

    log_mock.debug.assert_not_called()
    api_mock.sync_content.assert_called_once_with(sync_state)


def test_sync_content_not_exists(api_mock, log_mock):
    """Verify the sync_content task does not call the corresponding API method"""
    tasks.sync_content.delay(12354)
    log_mock.debug.assert_called_once_with(
        "Attempted to sync ContentSyncState that doesn't exist: id=%s",
        12354,
    )
    api_mock.sync_content.assert_not_called()


def test_create_website_backend(api_mock, log_mock):
    """Verify the create_website_backend task calls the appropriate API and backend methods"""
    website = WebsiteFactory.create()
    tasks.create_website_backend.delay(website.name)

    log_mock.debug.assert_not_called()
    api_mock.get_sync_backend.assert_called_once_with(website)
    api_mock.get_sync_backend.return_value.create_website_in_backend.assert_called_once()


def test_create_website_backend_not_exists(api_mock, log_mock):
    """Verify the create_website_backend task does not call API and backend methods"""
    tasks.create_website_backend.delay("fakesite")

    log_mock.debug.assert_called_once_with(
        "Attempted to create backend for Website that doesn't exist: name=%s",
        "fakesite",
    )
    api_mock.get_sync_backend.assert_not_called()


def test_sync_website_content(api_mock, log_mock):
    """Verify the sync_website_content task calls the appropriate API and backend methods"""
    website = WebsiteFactory.create()
    tasks.sync_website_content.delay(website.name)

    log_mock.debug.assert_not_called()
    api_mock.get_sync_backend.assert_called_once_with(website)
    api_mock.get_sync_backend.return_value.sync_all_content_to_backend.assert_called_once_with()


@pytest.mark.parametrize("has_actor", [True, False])
def test_sync_website_content_selected_content(api_mock, mocker, has_actor):
    """Lock by site and pass through only the selected content that belongs to it."""
    website = WebsiteFactory.create()
    selected = WebsiteContentFactory.create(website=website)
    deleted = WebsiteContentFactory.create(website=website)
    deleted.delete()
    WebsiteContentFactory.create(website=website)
    foreign_content = WebsiteContentFactory.create()
    user = UserFactory.create() if has_actor else None
    redis = mocker.patch("content_sync.decorators.get_redis_connection").return_value
    redis.lock.return_value.acquire.return_value = True

    tasks.sync_website_content.delay(
        website.name,
        commit_user_id=user.pk if user else None,
        content_ids=[selected.pk, deleted.pk, foreign_content.pk],
    )

    redis.lock.assert_called_once_with(
        f"sync_website_content-id-{website.name}", timeout=10
    )
    api_mock.get_sync_backend.assert_called_once_with(website)
    sync = api_mock.get_sync_backend.return_value.sync_all_content_to_backend
    sync.assert_called_once()
    options = sync.call_args.kwargs
    assert set(options["query_set"].values_list("pk", flat=True)) == {
        selected.pk,
        deleted.pk,
    }
    if user:
        assert options["commit_user"] == user
    else:
        assert "commit_user" not in options


def test_sync_website_content_commit_user(api_mock):
    """A commit user can also be supplied for a whole-site sync."""
    website = WebsiteFactory.create()
    user = UserFactory.create()

    tasks.sync_website_content.delay(website.name, commit_user_id=user.pk)

    backend = api_mock.get_sync_backend.return_value
    backend.sync_all_content_to_backend.assert_called_once_with(commit_user=user)


def test_sync_website_content_empty_selection(api_mock):
    """An explicit empty list skips Git even when the site has unsynced content."""
    pending = WebsiteContentFactory.create()

    tasks.sync_website_content.delay(pending.website.name, content_ids=[])

    api_mock.get_sync_backend.assert_not_called()


@pytest.mark.parametrize("missing", [False, True])
def test_sync_website_content_invalid_commit_user(api_mock, missing):
    """Resolve an active actor in the worker before opening the backend."""
    content = WebsiteContentFactory.create()
    user = UserFactory.create(is_active=False)
    user_id = user.pk
    if missing:
        user.delete()

    with pytest.raises(User.DoesNotExist):
        tasks.sync_website_content(
            content.website.name, commit_user_id=user_id, content_ids=[content.pk]
        )

    api_mock.get_sync_backend.assert_not_called()


def test_sync_website_content_not_exists(api_mock, log_mock):
    """Verify the sync_website_content task does not call API and backend methods for nonexistent site"""
    tasks.sync_website_content.delay("fakesite")

    log_mock.debug.assert_called_once_with(
        "Attempted to update backend for Website that doesn't exist: name=%s",
        "fakesite",
    )
    api_mock.get_sync_backend.assert_not_called()


def test_update_mass_build_pipelines(api_mock, mocker):
    """Verify that mass_build_sites pipelines are upserted under the proper conditions"""
    website = WebsiteFactory.create()
    mocker.patch("content_sync.tasks.Website.objects.get", return_value=website)
    fake_date = factory.Faker("date_time", tzinfo=pytz.utc)
    website.draft_build_date = None
    website.live_build_date = None
    tasks.update_mass_build_pipelines_on_publish.delay(
        version=VERSION_DRAFT, website_pk=website.pk
    )
    api_mock.get_mass_build_sites_pipeline.assert_any_call(VERSION_DRAFT)
    api_mock.get_mass_build_sites_pipeline.assert_any_call(VERSION_DRAFT, offline=True)
    assert api_mock.get_mass_build_sites_pipeline.call_count == 2
    website.draft_build_date = fake_date
    tasks.update_mass_build_pipelines_on_publish.delay(
        version=VERSION_DRAFT, website_pk=website.pk
    )
    assert api_mock.get_mass_build_sites_pipeline.call_count == 2
    tasks.update_mass_build_pipelines_on_publish.delay(
        version=VERSION_LIVE, website_pk=website.pk
    )
    api_mock.get_mass_build_sites_pipeline.assert_any_call(VERSION_LIVE)
    api_mock.get_mass_build_sites_pipeline.assert_any_call(VERSION_LIVE, offline=True)
    assert api_mock.get_mass_build_sites_pipeline.call_count == 4
    website.live_build_date = fake_date
    tasks.update_mass_build_pipelines_on_publish.delay(
        version=VERSION_LIVE, website_pk=website.pk
    )
    assert api_mock.get_mass_build_sites_pipeline.call_count == 4
    website.unpublish_status = PUBLISH_STATUS_NOT_STARTED
    for version in [VERSION_DRAFT, VERSION_LIVE]:
        api_mock.get_mass_build_sites_pipeline.reset_mock()
        tasks.update_mass_build_pipelines_on_publish.delay(
            version=version, website_pk=website.pk
        )
        # Publishing an unpublished site, e.g. a preview, refreshes only that version
        assert api_mock.get_mass_build_sites_pipeline.call_args_list == [
            mocker.call(version),
            mocker.call(version, offline=True),
        ]
    for unpublish_status in [PUBLISH_STATUS_NOT_STARTED, None]:
        website.unpublish_status = unpublish_status
        api_mock.get_mass_build_sites_pipeline.reset_mock()
        tasks.update_mass_build_pipelines_on_publish.delay(
            version=VERSION_LIVE, website_pk=website.pk, both_versions=True
        )
        # Unpublishing or republishing a site refreshes both versions, live first
        assert api_mock.get_mass_build_sites_pipeline.call_args_list == [
            mocker.call(VERSION_LIVE),
            mocker.call(VERSION_LIVE, offline=True),
            mocker.call(VERSION_DRAFT),
            mocker.call(VERSION_DRAFT, offline=True),
        ]


@pytest.mark.parametrize("both_versions", [True, False])
def test_update_mass_build_pipelines_extra_themes(
    api_mock, mocker, settings, both_versions
):
    """The mass builds of the extra themes should be upserted too for default theme course sites"""
    settings.OCW_DEFAULT_COURSE_THEME = "ocw-course-v2"
    settings.OCW_EXTRA_COURSE_THEMES = ["ocw-course-v3"]
    website = WebsiteFactory.create(
        starter=WebsiteStarterFactory.create(slug="ocw-course-v2"),
        live_build_date=now_in_utc() if both_versions else None,
        unpublish_status=PUBLISH_STATUS_NOT_STARTED if both_versions else None,
    )
    tasks.update_mass_build_pipelines_on_publish.delay(
        version=VERSION_LIVE, website_pk=website.pk, both_versions=both_versions
    )
    versions = [VERSION_LIVE, VERSION_DRAFT] if both_versions else [VERSION_LIVE]
    theme_kwargs = {"prefix": "ocw-course-v3", "theme_slug": "ocw-course-v3"}
    expected_calls = []
    for version in versions:
        expected_calls.extend(
            [
                mocker.call(version),
                mocker.call(version, offline=True),
                mocker.call(version, **theme_kwargs),
                mocker.call(version, offline=True, **theme_kwargs),
            ]
        )
    assert api_mock.get_mass_build_sites_pipeline.call_args_list == expected_calls
    assert (
        api_mock.get_mass_build_sites_pipeline.return_value.upsert_pipeline.call_count
        == len(expected_calls)
    )


def test_update_mass_build_pipelines_matches_upsert_command(mocker, settings):
    """Unpublishing should refresh the same mass build instances that upsert_mass_build_pipeline creates"""
    settings.CONTENT_SYNC_PIPELINE_BACKEND = "concourse"
    settings.OCW_DEFAULT_COURSE_THEME = "ocw-course-v2"
    settings.OCW_EXTRA_COURSE_THEMES = ["ocw-course-v3"]
    mocker.patch("content_sync.pipelines.concourse.PipelineApi.auth")
    upserted = []
    mocker.patch(
        "content_sync.pipelines.concourse.MassBuildSitesPipeline.upsert_pipeline",
        autospec=True,
        side_effect=lambda pipeline: upserted.append(pipeline.instance_vars),
    )
    website = WebsiteFactory.create(
        starter=WebsiteStarterFactory.create(slug="ocw-course-v2"),
        unpublish_status=PUBLISH_STATUS_NOT_STARTED,
    )
    tasks.update_mass_build_pipelines_on_publish.delay(
        version=VERSION_LIVE, website_pk=website.pk, both_versions=True
    )
    refreshed = sorted(upserted)
    upserted.clear()
    for offline in [False, True]:
        call_command("upsert_mass_build_pipeline", offline=offline)
        call_command(
            "upsert_mass_build_pipeline",
            offline=offline,
            prefix="ocw-course-v3",
            theme_slug="ocw-course-v3",
        )
    assert len(refreshed) == 8
    assert refreshed == sorted(upserted)


@pytest.mark.parametrize("backend_exists", [True, False])
@pytest.mark.parametrize("create_backend", [True, False])
@pytest.mark.parametrize("delete", [True, False])
def test_sync_unsynced_websites(api_mock, backend_exists, create_backend, delete):
    """
    Test that sync_all_content_to_backend is run on all websites needing a sync
    """
    api_mock.get_sync_backend.return_value.backend_exists.return_value = backend_exists
    website_synced = WebsiteFactory.create(
        has_unpublished_live=False,
        has_unpublished_draft=False,
        live_publish_status=PUBLISH_STATUS_SUCCEEDED,
        draft_publish_status=PUBLISH_STATUS_SUCCEEDED,
        latest_build_id_live=1,
        latest_build_id_draft=2,
    )
    websites_unsynced = WebsiteFactory.create_batch(2)
    with mute_signals(post_save):
        ContentSyncStateFactory.create(
            current_checksum="a1",
            synced_checksum="a1",
            content=WebsiteContentFactory.create(website=website_synced),
        )
    ContentSyncStateFactory.create_batch(
        2, content=WebsiteContentFactory.create(website=websites_unsynced[0])
    )
    ContentSyncStateFactory.create_batch(
        2, content=WebsiteContentFactory.create(website=websites_unsynced[1])
    )

    tasks.sync_unsynced_websites.delay(create_backends=create_backend, delete=delete)
    for website in websites_unsynced:
        api_mock.get_sync_backend.assert_any_call(website)
        website.refresh_from_db()
        assert website.has_unpublished_live is True
        assert website.has_unpublished_draft is True
        assert website.live_publish_status is None
        assert website.draft_publish_status is None
        assert website.latest_build_id_live is None
        assert website.latest_build_id_draft is None
    with pytest.raises(AssertionError):
        api_mock.get_sync_backend.assert_any_call(website_synced)
    assert (
        api_mock.get_sync_backend.return_value.sync_all_content_to_backend.call_count
        == (2 if (create_backend or backend_exists) else 0)
    )
    assert (
        api_mock.get_sync_backend.return_value.delete_orphaned_content_in_backend.call_count
        == (2 if delete and (create_backend or backend_exists) else 0)
    )
    backend = api_mock.get_sync_backend.return_value
    for call in backend.sync_all_content_to_backend.call_args_list:
        assert call.args == ()
        assert call.kwargs == {}
    for call in backend.delete_orphaned_content_in_backend.call_args_list:
        assert call.args == ()
        assert call.kwargs == {}


def test_sync_unsynced_websites_commit_user(api_mock):
    """An explicit actor is passed to both content sync and orphan cleanup."""
    user = UserFactory.create()
    sync_state = ContentSyncStateFactory.create()

    tasks.sync_unsynced_websites.delay(commit_user_id=user.pk, delete=True)

    api_mock.get_sync_backend.assert_called_once_with(sync_state.content.website)
    backend = api_mock.get_sync_backend.return_value
    backend.sync_all_content_to_backend.assert_called_once_with(commit_user=user)
    backend.delete_orphaned_content_in_backend.assert_called_once_with(commit_user=user)


@pytest.mark.parametrize("has_actor", [True, False])
def test_sync_unsynced_websites_selected_content(api_mock, has_actor):
    """A scoped sync includes selected deleted content and ignores other dirty content."""
    user = UserFactory.create() if has_actor else None
    website = WebsiteFactory.create()
    selected = WebsiteContentFactory.create(website=website)
    deleted = WebsiteContentFactory.create(website=website)
    deleted.delete()
    WebsiteContentFactory.create(website=website)
    other_website = WebsiteFactory.create()
    WebsiteContentFactory.create(website=other_website)
    Website.objects.filter(pk=other_website.pk).update(has_unpublished_live=False)
    content_ids = [selected.pk, deleted.pk]

    tasks.sync_unsynced_websites.delay(
        commit_user_id=user.pk if user else None, content_ids=content_ids
    )

    api_mock.get_sync_backend.assert_called_once_with(website)
    backend = api_mock.get_sync_backend.return_value
    backend.sync_all_content_to_backend.assert_called_once()
    kwargs = backend.sync_all_content_to_backend.call_args.kwargs
    assert set(kwargs["query_set"].values_list("pk", flat=True)) == set(content_ids)
    if user:
        assert kwargs["commit_user"] == user
    else:
        assert "commit_user" not in kwargs
    other_website.refresh_from_db()
    assert other_website.has_unpublished_live is False


def test_sync_unsynced_websites_empty_selection(api_mock):
    """An empty selected-content list does not fall back to syncing dirty websites."""
    user = UserFactory.create()
    ContentSyncStateFactory.create()

    tasks.sync_unsynced_websites.delay(commit_user_id=user.pk, content_ids=[])

    api_mock.get_sync_backend.assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
def test_sync_unsynced_websites_invalid_commit_user(api_mock, missing):
    """A removed or inactive actor fails before any website is synchronized."""
    user = UserFactory.create(is_active=False)
    user_id = user.pk
    if missing:
        user.delete()
    ContentSyncStateFactory.create()

    with pytest.raises(User.DoesNotExist):
        tasks.sync_unsynced_websites(commit_user_id=user_id)

    api_mock.get_sync_backend.assert_not_called()


@pytest.mark.parametrize("check_limit", [True, False])
def test_sync_all_websites_rate_limit_low(mocker, settings, check_limit):
    """Test that sync_unsynced_websites pauses if the GithubBackend is close to exceeding rate limit"""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    settings.GITHUB_RATE_LIMIT_CHECK = check_limit
    sleep_mock = mocker.patch("content_sync.api.sleep")
    mock_git_wrapper = mocker.patch("content_sync.backends.github.GithubApiWrapper")
    now = now_in_utc()
    mocker.patch("content_sync.api.now_in_utc", return_value=now)
    mock_git_wrapper.return_value.git.rate_limiting = (5, 5000)
    mock_git_wrapper.return_value.git.rate_limiting_resettime = (
        now + timedelta(seconds=1000)
    ).timestamp()
    ContentSyncStateFactory.create_batch(2)
    tasks.sync_unsynced_websites.delay()
    # each sync waits until the rate limit resets
    assert sleep_mock.call_args_list == (
        [mocker.call(pytest.approx(1000))] * 2 if check_limit else []
    )


@pytest.mark.parametrize(
    ("calls_left", "use_default_sleep"),
    [[5, False], [5000, True]],  # noqa: PT007
)
def test_sync_all_websites_rate_limit_sleep_length(
    mocker, settings, calls_left, use_default_sleep
):
    """Test that sync_unsynced_websites pauses if the GithubBackend is close to exceeding rate limit"""
    settings.GITHUB_RATE_LIMIT_MIN_SLEEP = 12
    settings.GITHUB_RATE_LIMIT_CHECK = True
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    sleep_mock = mocker.patch("content_sync.api.sleep")
    mock_git_wrapper = mocker.patch("content_sync.backends.github.GithubApiWrapper")
    now = now_in_utc()
    mocker.patch("content_sync.api.now_in_utc", return_value=now)
    mock_git_wrapper.return_value.git.rate_limiting = (calls_left, 5000)
    mock_git_wrapper.return_value.git.rate_limiting_resettime = (
        now + timedelta(seconds=1000)
    ).timestamp()
    ContentSyncStateFactory.create_batch(2)
    tasks.sync_unsynced_websites.delay()
    expected_sleep = 12 if use_default_sleep else pytest.approx(1000)
    assert sleep_mock.call_args_list == [mocker.call(expected_sleep)] * 2


def test_sync_all_websites_rate_limit_exceeded(settings, api_mock):
    """Test that sync_unsynced_websites halts if instantiating a GithubBackend exceeds the rate limit"""
    settings.GITHUB_RATE_LIMIT_CHECK = True
    api_mock.get_sync_backend.side_effect = RateLimitExceededException(
        status=403, data={}, headers={}
    )
    ContentSyncStateFactory.create_batch(2)
    with pytest.raises(RateLimitExceededException):
        tasks.sync_unsynced_websites.delay()
    api_mock.get_sync_backend.return_value.sync_all_content_to_backend.assert_not_called()


def test_publish_website_backend_draft(api_mock):
    """Verify that the appropriate backend calls are made by the publish_website_backend_draft task"""
    website = WebsiteFactory.create()
    tasks.publish_website_backend_draft(website.name)
    api_mock.publish_website.assert_called_once_with(website.name, VERSION_DRAFT)


def test_publish_website_backend_draft_error(mocker, api_mock):
    """Verify that the expected logging statement and return value are made if an error occurs"""
    api_mock.publish_website.side_effect = Exception()
    mock_log = mocker.patch("content_sync.tasks.log.exception")
    website = WebsiteFactory.create()
    result = tasks.publish_website_backend_draft(website.name)
    mock_log.assert_called_once_with("Error publishing draft site %s", website.name)
    assert result == website.name


def test_publish_website_backend_live(api_mock):
    """Verify that the appropriate backend calls are made by the publish_website_backend_live task"""
    website = WebsiteFactory.create()
    tasks.publish_website_backend_live(website.name)
    api_mock.publish_website.assert_called_once_with(website.name, VERSION_LIVE)


def test_publish_website_backend_live_error(mocker, api_mock):
    """Verify that the expected logging statement and return value are made if an error occurs"""
    api_mock.publish_website.side_effect = Exception()
    mock_log = mocker.patch("content_sync.tasks.log.exception")
    website = WebsiteFactory.create()
    result = tasks.publish_website_backend_live(website.name)
    mock_log.assert_called_once_with("Error publishing live site %s", website.name)
    assert result == website.name


def test_sync_github_site_configs(mocker):
    """sync_github_site_configs should call apis.github.sync_starter_configs with same args, kwargs"""
    mock_git = mocker.patch("content_sync.tasks.github")
    args = "https://github.com/testorg/testconfigs", ["site1/studio.yaml"]
    kwargs = {"commit": "abc123"}
    tasks.sync_github_site_configs.delay(*args, **kwargs)
    mock_git.sync_starter_configs.assert_called_once_with(*args, **kwargs)


def test_sync_github_site_configs_with_tag(mocker):
    """sync_github_site_configs should pass a tag on to apis.github.sync_starter_configs"""
    mock_git = mocker.patch("content_sync.tasks.github")
    args = "https://github.com/testorg/testconfigs", []
    kwargs = {"commit": "abc123", "tag": "2026.11.3.1"}
    tasks.sync_github_site_configs.delay(*args, **kwargs)
    mock_git.sync_starter_configs.assert_called_once_with(*args, **kwargs)


def test_upsert_web_publishing_pipeline(api_mock):
    """upsert_web_publishing_pipeline should call api.get_site_pipeline"""
    website = WebsiteFactory.create()
    tasks.upsert_website_publishing_pipeline.delay(website.name)
    api_mock.get_site_pipeline.assert_called_once_with(website)


def test_upsert_web_publishing_pipeline_missing(api_mock, log_mock):
    """upsert_web_publishing_pipeline should log a debug message if the website doesn't exist"""
    tasks.upsert_website_publishing_pipeline.delay("fake")
    log_mock.debug.assert_called_once_with(
        "Attempted to create pipeline for Website that doesn't exist: name=%s",
        "fake",
    )
    api_mock.get_site_pipeline.assert_not_called()


@pytest.mark.parametrize("create_backend", [True, False])
@pytest.mark.parametrize("unpause", [True, False])
@pytest.mark.parametrize("hugo_args", [None, "--baseURL /"])
@pytest.mark.parametrize(("chunk_size", "chunks"), [[3, 1], [2, 2]])  # noqa: PT007
def test_upsert_pipelines(  # pylint:disable=too-many-arguments, unused-argument  # noqa: PLR0913, PLR0917
    mocker, mocked_celery, create_backend, unpause, hugo_args, chunk_size, chunks
):
    """upsert_pipelines calls upsert_pipeline_batch with correct arguments"""
    websites = WebsiteFactory.create_batch(3)
    website_names = sorted([website.name for website in websites])
    commit_user_id = UserFactory.create().pk if create_backend else None
    mock_batch = mocker.patch("content_sync.tasks.upsert_website_pipeline_batch.s")
    with pytest.raises(TabError):
        tasks.upsert_pipelines.delay(
            website_names,
            create_backend=create_backend,
            unpause=unpause,
            hugo_args=hugo_args,
            chunk_size=chunk_size,
            commit_user_id=commit_user_id,
        )
    mock_batch.assert_any_call(
        website_names[0:chunk_size],
        create_backend=create_backend,
        unpause=unpause,
        hugo_args=hugo_args,
        commit_user_id=commit_user_id,
    )
    if chunks > 1:
        mock_batch.assert_any_call(
            website_names[chunk_size:],
            create_backend=create_backend,
            unpause=unpause,
            hugo_args=hugo_args,
            commit_user_id=commit_user_id,
        )


@pytest.mark.parametrize("unpause", [True, False])
def test_upsert_theme_assets_pipeline(  # pylint:disable=unused-argument
    settings, mocker, mocked_celery, unpause
):
    """Calls upsert_theme_assets_pipeline and unpauses if asked"""
    settings.CONTENT_SYNC_PIPELINE_BACKEND = "concourse"
    mocker.patch("content_sync.pipelines.concourse.PipelineApi.auth")
    mock_pipeline_unpause = mocker.patch(
        "content_sync.pipelines.concourse.ThemeAssetsPipeline.unpause_pipeline"
    )
    mock_upsert_pipeline = mocker.patch(
        "content_sync.pipelines.concourse.ThemeAssetsPipeline.upsert_pipeline",
    )
    tasks.upsert_theme_assets_pipeline(unpause=unpause)
    mock_upsert_pipeline.assert_called_once()
    if unpause:
        mock_pipeline_unpause.assert_called_once_with(
            BaseThemeAssetsPipeline.PIPELINE_NAME
        )
    else:
        mock_pipeline_unpause.assert_not_called()


@pytest.mark.parametrize(
    ("create_backend", "use_commit_user"), [(False, False), (True, False), (True, True)]
)
@pytest.mark.parametrize("unpause", [True, False])
@pytest.mark.parametrize("hugo_args", [None, "--baseURL /"])
@pytest.mark.parametrize("check_limit", [True, False])
def test_upsert_website_pipeline_batch(  # pylint:disable=too-many-arguments  # noqa: PLR0913, PLR0917
    mocker, settings, create_backend, use_commit_user, unpause, hugo_args, check_limit
):
    """upsert_website_pipeline_batch should make the expected function calls"""
    settings.GITHUB_RATE_LIMIT_CHECK = check_limit
    settings.OCW_EXTRA_COURSE_THEMES = []  # No extra themes for this test
    mock_get_backend = mocker.patch("content_sync.tasks.api.get_sync_backend")
    mock_get_pipeline = mocker.patch("content_sync.tasks.api.get_site_pipeline")
    mock_throttle = mocker.patch("content_sync.tasks.api.throttle_git_backend_calls")
    # Sort the websites, not just their names: only the first one processed gets
    # api=None, and "site-name-100" sorts before "site-name-99".
    websites = sorted(WebsiteFactory.create_batch(2), key=lambda site: site.name)
    website_names = [website.name for website in websites]
    commit_user = UserFactory.create() if use_commit_user else None
    tasks.upsert_website_pipeline_batch(
        website_names,
        create_backend=create_backend,
        unpause=unpause,
        hugo_args=hugo_args,
        commit_user_id=commit_user.pk if commit_user else None,
    )
    mock_get_pipeline.assert_any_call(websites[0], hugo_args=hugo_args, api=None)
    mock_get_pipeline.assert_any_call(websites[1], hugo_args=hugo_args, api=mocker.ANY)
    if create_backend:
        for website in websites:
            mock_get_backend.assert_any_call(website)
        mock_throttle.assert_any_call(mock_get_backend.return_value)
        mock_backend = mock_get_backend.return_value
        assert mock_backend.create_website_in_backend.call_count == 2
        sync_kwargs = {"commit_user": commit_user} if use_commit_user else {}
        assert mock_backend.sync_all_content_to_backend.call_args_list == [
            mocker.call(**sync_kwargs),
            mocker.call(**sync_kwargs),
        ]
    else:
        mock_get_backend.assert_not_called()
    mock_pipeline = mock_get_pipeline.return_value
    assert mock_pipeline.upsert_pipeline.call_count == 2
    if unpause:
        mock_pipeline.unpause_pipeline.assert_any_call(VERSION_DRAFT)
        mock_pipeline.unpause_pipeline.assert_any_call(VERSION_LIVE)
    else:
        mock_pipeline.unpause_pipeline.assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
def test_upsert_website_pipeline_batch_invalid_commit_user(api_mock, missing):
    """An unavailable operator fails clearly before syncing or changing pipelines."""
    user = UserFactory.create(is_active=False)
    user_id = user.pk
    if missing:
        user.delete()
    website = WebsiteFactory.create()

    with pytest.raises(
        User.DoesNotExist,
        match=f"commit user {user_id} does not exist or is inactive",
    ):
        tasks.upsert_website_pipeline_batch(
            [website.name], create_backend=True, commit_user_id=user_id
        )

    api_mock.get_sync_backend.assert_not_called()
    api_mock.get_site_pipeline.assert_not_called()


@pytest.mark.parametrize("unpause", [True, False])
@pytest.mark.parametrize("unpublished", [True, False])
def test_upsert_website_pipeline_batch_with_extra_themes(
    mocker, settings, unpause, unpublished
):
    """upsert_website_pipeline_batch should create extra theme pipelines for OCW sites"""
    settings.OCW_DEFAULT_COURSE_THEME = "ocw-course-v2"
    settings.OCW_EXTRA_COURSE_THEMES = ["ocw-course-v3", "ocw-course-v4"]
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.TestBackend"
    settings.CONTENT_SYNC_PIPELINE_BACKEND = "concourse"

    mock_get_pipeline = mocker.patch("content_sync.tasks.api.get_site_pipeline")

    ocw_starter = WebsiteStarterFactory.create(slug="ocw-course-v2")
    other_starter = WebsiteStarterFactory.create(slug="other-site-type")

    ocw_website = WebsiteFactory.create(
        starter=ocw_starter,
        unpublish_status=PUBLISH_STATUS_NOT_STARTED if unpublished else None,
    )
    other_website = WebsiteFactory.create(starter=other_starter)

    website_names = [ocw_website.name, other_website.name]
    tasks.upsert_website_pipeline_batch(website_names, unpause=unpause)

    assert mock_get_pipeline.call_count == 4

    mock_get_pipeline.assert_any_call(other_website, hugo_args="", api=mocker.ANY)
    mock_get_pipeline.assert_any_call(ocw_website, hugo_args="", api=mocker.ANY)

    mock_get_pipeline.assert_any_call(
        ocw_website,
        hugo_args="",
        api=mocker.ANY,
        theme_slug="ocw-course-v3",
        prefix="ocw-course-v3",
    )
    mock_get_pipeline.assert_any_call(
        ocw_website,
        hugo_args="",
        api=mocker.ANY,
        theme_slug="ocw-course-v4",
        prefix="ocw-course-v4",
    )

    unpaused = [
        call.args[0]
        for call in mock_get_pipeline.return_value.unpause_pipeline.call_args_list
    ]
    if not unpause:
        assert unpaused == []
    elif unpublished:
        # The unpublished site's live pipelines stay paused, the other site's don't
        assert unpaused == [
            VERSION_DRAFT,
            f"{VERSION_DRAFT}-ocw-course-v3",
            f"{VERSION_DRAFT}-ocw-course-v4",
            VERSION_LIVE,
            VERSION_DRAFT,
        ]
    else:
        assert unpaused == [
            VERSION_LIVE,
            VERSION_DRAFT,
            f"{VERSION_LIVE}-ocw-course-v3",
            f"{VERSION_DRAFT}-ocw-course-v3",
            f"{VERSION_LIVE}-ocw-course-v4",
            f"{VERSION_DRAFT}-ocw-course-v4",
            VERSION_LIVE,
            VERSION_DRAFT,
        ]


@pytest.mark.parametrize("prepublish", [True, False])
@pytest.mark.parametrize("version", [VERSION_DRAFT, VERSION_LIVE])
@pytest.mark.parametrize(("chunk_size", "commit_user_id"), [(3, None), (2, 123)])
@pytest.mark.parametrize("has_mass_build", [True, False])
@pytest.mark.parametrize("no_mass_build", [True, False])
@pytest.mark.parametrize("sync_with_delete", [True, False])
def test_publish_websites(  # pylint:disable=unused-argument,too-many-arguments  # noqa: PLR0913, PLR0917
    mocker,
    mocked_celery,
    api_mock,
    version,
    chunk_size,
    commit_user_id,
    prepublish,
    has_mass_build,
    no_mass_build,
    sync_with_delete,
):
    """Every publish batch receives the same commit user ID and pipeline options."""
    websites = WebsiteFactory.create_batch(3)
    website_names = sorted([website.name for website in websites])
    mock_batch = mocker.patch("content_sync.tasks.publish_website_batch.s")
    mocker.patch(
        "content_sync.tasks.api.get_mass_build_sites_pipeline",
        return_value=(mocker.Mock() if has_mass_build else None),
    )
    trigger_pipeline = no_mass_build or not has_mass_build
    mock_mass_build = mocker.patch("content_sync.tasks.trigger_mass_build.si")
    with pytest.raises(TabError):
        tasks.publish_websites.delay(
            website_names,
            version,
            chunk_size=chunk_size,
            prepublish=prepublish,
            no_mass_build=no_mass_build,
            sync_with_delete=sync_with_delete,
            commit_user_id=commit_user_id,
        )
    assert mock_batch.call_args_list == [
        mocker.call(
            website_names[start : start + chunk_size],
            version,
            prepublish=prepublish,
            trigger_pipeline=trigger_pipeline,
            commit_user_id=commit_user_id,
        )
        for start in range(0, len(website_names), chunk_size)
    ]
    if not trigger_pipeline:
        mock_mass_build.assert_called_once_with(
            version, sync_with_delete=sync_with_delete
        )
    else:
        mock_mass_build.assert_not_called()


@pytest.mark.parametrize("prepublish", [True, False])
@pytest.mark.parametrize("trigger", [True, False])
@pytest.mark.parametrize("version", [VERSION_DRAFT, VERSION_LIVE])
@pytest.mark.parametrize("with_user", [True, False])
def test_publish_website_batch(mocker, version, prepublish, trigger, with_user):
    """publish_website_batch should make the expected function calls"""
    mock_import_string = mocker.patch("content_sync.tasks.import_string")
    mock_publish_website = mocker.patch("content_sync.api.publish_website")
    mock_throttle = mocker.patch("content_sync.tasks.api.throttle_git_backend_calls")
    website_names = sorted([website.name for website in WebsiteFactory.create_batch(3)])
    user = UserFactory.create() if with_user else None
    expected_api = (
        mock_import_string.return_value.get_api.return_value if trigger else None
    )
    tasks.publish_website_batch(
        website_names,
        version,
        prepublish=prepublish,
        trigger_pipeline=trigger,
        commit_user_id=user.pk if user else None,
    )
    for name in website_names:
        mock_publish_website.assert_any_call(
            name,
            version,
            pipeline_api=expected_api,
            prepublish=prepublish,
            trigger_pipeline=trigger,
            commit_user=user,
        )
    assert mock_throttle.call_count == len(website_names)
    assert mock_import_string.call_count == (
        len(website_names) + 1 if trigger else len(website_names)
    )


@pytest.mark.parametrize("missing", [True, False])
def test_publish_website_batch_invalid_commit_user(api_mock, missing):
    """Reject a deleted or inactive commit user before publishing any sites."""
    user = UserFactory.create(is_active=False)
    user_id = user.pk
    if missing:
        user.delete()

    with pytest.raises(User.DoesNotExist):
        tasks.publish_website_batch(["course"], VERSION_LIVE, commit_user_id=user_id)

    api_mock.publish_website.assert_not_called()


@fixture(params=[GithubBackend, GitlabBackend])
def publish_git(request, mocker, settings):
    """Run the real backend sync and merge methods against mocked Git services."""
    backend = request.param
    settings.CONTENT_SYNC_BACKEND = f"{backend.__module__}.{backend.__name__}"
    settings.CONTENT_SYNC_PIPELINE_BACKEND = None
    settings.PREPUBLISH_ACTIONS = []
    mocker.patch("content_sync.api.throttle_git_backend_calls")
    if backend is GithubBackend:
        mocker.patch("content_sync.apis.github.get_token")
        github = mocker.patch("content_sync.apis.github.Github").return_value
        repo = github.get_organization.return_value.get_repo.return_value
        commit = repo.create_git_commit
        wrapper = GithubApiWrapper
    else:
        settings.GIT_API_URL = "https://gitlab.example.com"
        gitlab = mocker.patch("content_sync.apis.gitlab._gitlab_client").return_value
        repo = gitlab.projects.get.return_value
        repo.repository_tree.return_value = []
        commit = repo.commits.create
        wrapper = GitlabApiWrapper
    return SimpleNamespace(
        backend=backend,
        commit=commit,
        merge=mocker.patch.object(wrapper, "merge_branches", autospec=True),
    )


def _assert_publish_commits(publish_git, name, email):
    """Check the identity sent to the provider for both content commits."""
    assert publish_git.commit.call_count == 2
    for call in publish_git.commit.call_args_list:
        if publish_git.backend is GithubBackend:
            for field in ("author", "committer"):
                assert call.kwargs[field]._identity == {"name": name, "email": email}  # noqa: SLF001
        else:
            commit = call.args[0]
            assert (commit["author_name"], commit["author_email"]) == (name, email)


@pytest.mark.parametrize("version", [VERSION_DRAFT, VERSION_LIVE])
@pytest.mark.parametrize("anonymous", [True, False])
@pytest.mark.parametrize("with_user", [True, False])
def test_publish_commit_identity(publish_git, settings, version, anonymous, with_user):
    """Both syncs use the specified commit user or default to the editor."""
    settings.FEATURES = {**settings.FEATURES, features.GIT_ANONYMOUS_COMMITS: anonymous}
    user = UserFactory.create() if with_user else None
    editor = UserFactory.create()
    site = WebsiteFactory.create()
    page = WebsiteContentFactory.create(
        website=site, is_page_content=True, owner=site.owner, updated_by=editor
    )

    def edit_during_first_commit(*_args, **_kwargs):
        if publish_git.commit.call_count == 1:
            page.title = "An edit made while publishing"
            page.save(update_fields=["title"])
        return publish_git.commit.return_value

    publish_git.commit.side_effect = edit_during_first_commit
    if with_user:
        assert tasks.publish_website_batch(
            [site.name], version, trigger_pipeline=False, commit_user_id=user.pk
        )
    else:
        api.trigger_publish(site.name, version)

    author = user or editor
    _assert_publish_commits(
        publish_git,
        f"user_{author.pk}" if anonymous else author.name,
        settings.GIT_DEFAULT_USER_EMAIL if anonymous else author.email,
    )
    page.refresh_from_db()
    assert page.content_sync_state.is_synced
    assert (page.owner, page.updated_by) == (site.owner, editor)


@fixture
def prepublish_transcripts(publish_git, settings, mocker):
    """Run the listing action alongside a second configured action."""
    settings.PREPUBLISH_ACTIONS = [
        "content_sync.tasks.update_website_in_root_website",
        "videos.tasks.update_transcripts_for_website",
    ]
    return mocker.patch("videos.tasks.update_transcripts_for_website")


@pytest.mark.parametrize("with_user", [False, True])
@pytest.mark.parametrize("with_edit", [False, True])
def test_root_prepublish_edits(
    prepublish_transcripts, settings, mocker, with_user, with_edit
):
    """Only a full root publish includes edits made by another prepublish action."""
    root = WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME)
    site = WebsiteFactory.create()
    WebsiteContentFactory.create(website=site, type="sitemetadata")

    def update_transcripts(website, **_kwargs):
        if website == root:
            listing = WebsiteContent.objects.get(website=root, filename=site.short_id)
            assert listing.content_sync_state.is_synced
            if with_edit:
                WebsiteContentFactory.create(
                    website=root, is_page_content=True, filename="other"
                )

    prepublish_transcripts.side_effect = update_transcripts
    if with_user:
        api.publish_website(site.name, VERSION_DRAFT, commit_user=UserFactory.create())
    else:
        api.trigger_publish(site.name, VERSION_DRAFT)

    assert prepublish_transcripts.call_args_list == [
        mocker.call(root, version=VERSION_DRAFT),
        mocker.call(site, version=VERSION_DRAFT),
    ]
    root.refresh_from_db()
    assert root.has_unpublished_draft is (with_user and with_edit)
    if with_edit:
        other = WebsiteContent.objects.get(website=root, filename="other")
        assert other.content_sync_state.is_synced == (not with_user)


@pytest.mark.parametrize("version", [VERSION_DRAFT, VERSION_LIVE])
@pytest.mark.parametrize("root_has_unpublished", [True, False])
def test_prepublish_root_listing(
    publish_git, settings, prepublish_transcripts, version, root_has_unpublished
):
    """Only the selected listing syncs, even if publishing also merges the root."""
    settings.FEATURES = {**settings.FEATURES, features.GIT_ANONYMOUS_COMMITS: False}
    user = UserFactory.create()
    editor = UserFactory.create()
    site = WebsiteFactory.create()
    WebsiteContentFactory.create(website=site, type="sitemetadata")
    root = WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME)
    listing = WebsiteContentFactory.create(
        website=root,
        type="website",
        is_page_content=True,
        dirpath=WEBSITE_LISTING_DIRPATH,
        filename=site.short_id,
        owner=root.owner,
        updated_by=editor,
    )
    pending = WebsiteContentFactory.create(
        website=root, is_page_content=True, updated_by=editor
    )
    # Pending sync states can exist even when Studio allows the root to publish.
    Website.objects.filter(pk=root.pk).update(
        **{f"has_unpublished_{version}": root_has_unpublished}
    )

    assert tasks.publish_website_batch(
        [site.name],
        version,
        prepublish=True,
        trigger_pipeline=False,
        commit_user_id=user.pk,
    )

    published_sites = [site] if root_has_unpublished else [root, site]
    assert prepublish_transcripts.call_count == len(published_sites)
    for published_site in published_sites:
        prepublish_transcripts.assert_any_call(published_site, version=version)
    _assert_publish_commits(publish_git, user.name, user.email)
    listing.refresh_from_db()
    assert listing.title == site.title
    assert listing.content_sync_state.is_synced
    assert (listing.owner, listing.updated_by) == (root.owner, editor)
    pending.refresh_from_db()
    assert not pending.content_sync_state.is_synced
    root.refresh_from_db()
    assert getattr(root, f"has_unpublished_{version}")
    targets = [settings.GIT_BRANCH_PREVIEW]
    if version == VERSION_LIVE:
        targets.append(settings.GIT_BRANCH_RELEASE)
    assert [
        (call.args[0].website, call.args[2])
        for call in publish_git.merge.call_args_list
    ] == [(website, target) for website in published_sites for target in targets]


@pytest.mark.parametrize(
    ("old_status", "new_status", "should_check", "should_update"),
    [
        [PUBLISH_STATUS_SUCCEEDED, None, False, False],  # noqa: PT007
        [PUBLISH_STATUS_NOT_STARTED, PUBLISH_STATUS_STARTED, True, True],  # noqa: PT007
        [  # noqa: PT007
            PUBLISH_STATUS_NOT_STARTED,
            PUBLISH_STATUS_NOT_STARTED,
            True,
            False,
        ],
    ],
)
@pytest.mark.parametrize("pipeline", [None, "concourse"])
def test_check_incomplete_publish_build_statuses(  # noqa: PLR0913, PLR0917
    settings,
    mocker,
    api_mock,
    old_status,
    new_status,
    should_check,
    should_update,
    pipeline,
):  # pylint:disable=too-many-arguments,too-many-locals
    """check_incomplete_publish_build_statuses should update statuses of pipeline builds"""
    settings.CONTENT_SYNC_PIPELINE_BACKEND = pipeline
    mock_update_status = mocker.patch("content_sync.tasks.update_website_status")
    now = now_in_utc()
    draft_site_in_query = WebsiteFactory.create(
        draft_publish_status_updated_on=now
        - timedelta(seconds=settings.PUBLISH_STATUS_WAIT_TIME + 5),
        draft_publish_status=old_status,
        latest_build_id_draft=1,
    )
    draft_site_to_exclude_time = WebsiteFactory.create(
        draft_publish_status_updated_on=now
        - timedelta(seconds=settings.PUBLISH_STATUS_WAIT_TIME - 5),
        draft_publish_status=old_status,
        latest_build_id_draft=2,
    )
    draft_site_to_exclude_status = WebsiteFactory.create(
        draft_publish_status_updated_on=now
        - timedelta(seconds=settings.PUBLISH_STATUS_WAIT_TIME + 5),
        draft_publish_status=PUBLISH_STATUS_SUCCEEDED,
        latest_build_id_draft=2,
    )
    live_site_in_query = WebsiteFactory.create(
        live_publish_status_updated_on=now
        - timedelta(seconds=settings.PUBLISH_STATUS_WAIT_TIME + 5),
        live_publish_status=old_status,
        latest_build_id_live=3,
    )
    live_site_excluded_time = WebsiteFactory.create(
        live_publish_status_updated_on=now
        - timedelta(seconds=settings.PUBLISH_STATUS_WAIT_TIME - 5),
        live_publish_status=old_status,
        latest_build_id_live=4,
    )
    live_site_excluded_status = WebsiteFactory.create(
        live_publish_status_updated_on=now
        - timedelta(seconds=settings.PUBLISH_STATUS_WAIT_TIME + 5),
        live_publish_status=None,
        latest_build_id_live=4,
    )
    api_mock.get_site_pipeline.return_value.get_build_status.return_value = new_status
    tasks.check_incomplete_publish_build_statuses.delay()
    for website, version, build_id in [
        (draft_site_in_query, VERSION_DRAFT, 1),
        (live_site_in_query, VERSION_LIVE, 3),
    ]:
        if should_check and pipeline is not None:
            api_mock.get_site_pipeline.assert_any_call(website)
            api_mock.get_site_pipeline.return_value.get_build_status.assert_any_call(
                getattr(website, f"latest_build_id_{version}")
            )
            if should_update:
                mock_update_status.assert_any_call(
                    website, version, new_status, mocker.ANY, build_id=build_id
                )
        else:
            with pytest.raises(AssertionError):
                api_mock.get_site_pipeline.assert_any_call(website)
    # only the two sites in the query get a status update, and only when it changed
    assert mock_update_status.call_count == (
        2 if should_check and should_update and pipeline is not None else 0
    )
    for website in [
        draft_site_to_exclude_time,
        draft_site_to_exclude_status,
        live_site_excluded_time,
        live_site_excluded_status,
    ]:
        with pytest.raises(AssertionError):
            api_mock.get_site_pipeline.assert_any_call(website)


def test_check_incomplete_publish_build_statuses_no_setting(settings, api_mock):
    """Pipeline apis should not be called if settings.CONTENT_SYNC_PIPELINE_BACKEND is not set"""
    settings.CONTENT_SYNC_PIPELINE_BACKEND = None
    stuck_website = WebsiteFactory.create(
        draft_publish_status_updated_on=now_in_utc()
        - timedelta(seconds=settings.PUBLISH_STATUS_CUTOFF + 5),
        draft_publish_status=PUBLISH_STATUS_NOT_STARTED,
        latest_build_id_draft=1,
    )
    api_mock.get_site_pipeline.return_value.get_build_status.return_value = (
        PUBLISH_STATUS_NOT_STARTED
    )
    tasks.check_incomplete_publish_build_statuses.delay()
    api_mock.get_site_pipeline.assert_not_called()
    stuck_website.refresh_from_db()
    assert stuck_website.draft_publish_status == PUBLISH_STATUS_NOT_STARTED


def test_check_incomplete_publish_build_statuses_abort(settings, api_mock):
    """A website whose publish status has not changed after the cutoff time should be aborted"""
    stuck_website = WebsiteFactory.create(
        draft_publish_status_updated_on=now_in_utc()
        - timedelta(seconds=settings.PUBLISH_STATUS_CUTOFF + 5),
        draft_publish_status=PUBLISH_STATUS_NOT_STARTED,
        latest_build_id_draft=1,
    )
    api_mock.get_site_pipeline.return_value.get_build_status.return_value = (
        PUBLISH_STATUS_NOT_STARTED
    )
    tasks.check_incomplete_publish_build_statuses.delay()
    api_mock.get_site_pipeline.return_value.abort_build.assert_called_once_with(
        stuck_website.latest_build_id_draft
    )
    stuck_website.refresh_from_db()
    assert stuck_website.draft_publish_status == PUBLISH_STATUS_ABORTED


def test_check_incomplete_publish_build_statuses_404(settings, mocker, api_mock):
    """A website with a non-existent pipeline/build should have publishing status set to errored"""
    mock_log = mocker.patch("content_sync.tasks.log.error")
    bad_build_website = WebsiteFactory.create(
        draft_publish_status_updated_on=now_in_utc()
        - timedelta(seconds=settings.PUBLISH_STATUS_CUTOFF + 5),
        draft_publish_status=PUBLISH_STATUS_NOT_STARTED,
        latest_build_id_draft=1,
    )
    api_mock.get_site_pipeline.return_value.get_build_status.side_effect = HTTPError(
        response=mocker.Mock(status_code=404)
    )
    tasks.check_incomplete_publish_build_statuses.delay()
    mock_log.assert_called_once_with(
        "Could not find %s build %s for %s",
        VERSION_DRAFT,
        bad_build_website.latest_build_id_draft,
        bad_build_website.name,
    )
    bad_build_website.refresh_from_db()
    assert bad_build_website.draft_publish_status == PUBLISH_STATUS_ERRORED


def test_check_incomplete_publish_build_statuses_500(settings, mocker, api_mock):
    """An error should be logged and status not updated if querying for the build status returns a non-404 error"""
    mock_log = mocker.patch("content_sync.tasks.log.exception")
    website = WebsiteFactory.create(
        live_publish_status_updated_on=now_in_utc()
        - timedelta(seconds=settings.PUBLISH_STATUS_WAIT_TIME + 5),
        live_publish_status=PUBLISH_STATUS_NOT_STARTED,
        latest_build_id_live=1,
    )
    api_mock.get_site_pipeline.return_value.get_build_status.side_effect = HTTPError(
        response=mocker.Mock(status_code=500)
    )
    tasks.check_incomplete_publish_build_statuses.delay()
    mock_log.assert_called_once_with(
        "Error updating publishing status for website %s", website.name
    )
    website.refresh_from_db()
    assert website.live_publish_status == PUBLISH_STATUS_NOT_STARTED


@pytest.mark.parametrize("sync_with_delete", [True, False])
@pytest.mark.parametrize("backend", ["concourse", None])
@pytest.mark.parametrize("version", [VERSION_DRAFT, VERSION_LIVE])
def test_trigger_mass_build(settings, mocker, backend, version, sync_with_delete):
    """trigger_mass_build should get the right pipeline variant and trigger it"""
    settings.CONTENT_SYNC_PIPELINE_BACKEND = backend
    mock_get_pipeline = mocker.patch(
        "content_sync.tasks.api.get_mass_build_sites_pipeline"
    )
    mock_pipeline = mock_get_pipeline.return_value
    tasks.trigger_mass_build.delay(version, sync_with_delete=sync_with_delete)
    if backend == "concourse":
        mock_get_pipeline.assert_called_once_with(
            version, sync_with_delete=sync_with_delete
        )
        if sync_with_delete:
            mock_pipeline.upsert_pipeline.assert_called_once_with()
        else:
            mock_pipeline.upsert_pipeline.assert_not_called()
        mock_pipeline.unpause.assert_called_once_with()
        mock_pipeline.trigger.assert_called_once_with()
    else:
        mock_get_pipeline.assert_not_called()


@pytest.mark.parametrize("backend", ["concourse", None])
@pytest.mark.parametrize("is_default_theme_site", [True, False])
def test_trigger_unpublished_removal(settings, mocker, backend, is_default_theme_site):
    """trigger_unpublished_removal should call trigger_pipeline_build if enabled"""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.TestBackend"
    settings.CONTENT_SYNC_PIPELINE_BACKEND = backend
    settings.OCW_DEFAULT_COURSE_THEME = "ocw-course-v2"
    settings.OCW_EXTRA_COURSE_THEMES = ["ocw-course-v3"]
    mocker.patch("content_sync.pipelines.concourse.PipelineApi.auth")
    mock_remove_website_in_root_website = mocker.patch(
        "content_sync.tasks.remove_website_in_root_website"
    )
    mock_pipeline_unpause = mocker.patch(
        "content_sync.pipelines.concourse.BaseUnpublishedSiteRemovalPipeline.unpause_pipeline"
    )
    mock_pipeline_pause = mocker.patch(
        "content_sync.pipelines.concourse.SitePipeline.pause_pipeline"
    )
    mock_pipeline_trigger = mocker.patch(
        "content_sync.pipelines.concourse.BaseUnpublishedSiteRemovalPipeline.trigger_pipeline_build"
    )
    pipeline_name = BaseUnpublishedSiteRemovalPipeline.PIPELINE_NAME
    site = WebsiteFactory.create(
        starter=WebsiteStarterFactory.create(slug="ocw-course-v2")
        if is_default_theme_site
        else WebsiteStarterFactory.create()
    )
    mock_rerun = mocker.patch("content_sync.tasks.rerun_unpublished_removal")
    tasks.trigger_unpublished_removal.delay(site.name)
    mock_remove_website_in_root_website.assert_called_once_with(site)
    if backend == "concourse":
        assert [call.args[0] for call in mock_pipeline_pause.call_args_list] == (
            [VERSION_LIVE, f"{VERSION_LIVE}-ocw-course-v3"]
            if is_default_theme_site
            else [VERSION_LIVE]
        )
        mock_pipeline_unpause.assert_called_once_with(pipeline_name)
        mock_pipeline_trigger.assert_called_once_with(pipeline_name)
        mock_rerun.delay.assert_called_once_with(site.name)
    else:
        mock_pipeline_trigger.assert_not_called()
        mock_pipeline_unpause.assert_not_called()
        mock_rerun.delay.assert_not_called()


def test_trigger_unpublished_removal_queues_rerun_after_removal(
    mocker, unpublish_api_mock
):
    """trigger_unpublished_removal should queue the re-run once the pipelines are paused and the removal triggered"""
    WebsiteFactory.create(name="ocw-www")
    site = WebsiteFactory.create()
    calls = []
    mock_site_pipeline = unpublish_api_mock.get_site_pipeline.return_value
    mock_site_pipeline.pause_pipeline.side_effect = lambda *_: calls.append("pause")
    removal_pipeline = unpublish_api_mock.get_unpublished_removal_pipeline.return_value
    removal_pipeline.trigger.side_effect = lambda: calls.append("trigger")
    mock_rerun = mocker.patch("content_sync.tasks.rerun_unpublished_removal")
    mock_rerun.delay.side_effect = lambda *_: calls.append("rerun")
    tasks.trigger_unpublished_removal(site.name)
    mock_rerun.delay.assert_called_once_with(site.name)
    assert calls[-1] == "rerun"
    assert calls.index("pause") < calls.index("trigger") < calls.index("rerun")


@fixture
def unpublish_api_mock(mocker, settings):
    """
    Mock the content_sync.api calls made when unpublishing. The functions are patched
    one by one rather than the whole module, so calls between them are mocked too.
    """
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.TestBackend"
    settings.CONTENT_SYNC_PIPELINE_BACKEND = "concourse"
    return SimpleNamespace(
        get_site_pipeline=mocker.patch("content_sync.api.get_site_pipeline"),
        get_sync_backend=mocker.patch("content_sync.api.get_sync_backend"),
        get_unpublished_removal_pipeline=mocker.patch(
            "content_sync.api.get_unpublished_removal_pipeline"
        ),
    )


def test_trigger_unpublished_removal_listing_already_removed(
    mocker, unpublish_api_mock
):
    """trigger_unpublished_removal should still take the site down if its root website listing is already gone"""
    mocker.patch("content_sync.tasks.rerun_unpublished_removal")
    WebsiteFactory.create(name="ocw-www")
    site = WebsiteFactory.create()
    assert tasks.trigger_unpublished_removal(site.name) is True
    unpublish_api_mock.get_sync_backend.assert_not_called()
    unpublish_api_mock.get_site_pipeline.assert_called_once_with(site)
    mock_site_pipeline = unpublish_api_mock.get_site_pipeline.return_value
    mock_site_pipeline.pause_pipeline.assert_any_call(VERSION_LIVE)
    removal_pipeline = unpublish_api_mock.get_unpublished_removal_pipeline.return_value
    removal_pipeline.unpause.assert_called_once_with()
    removal_pipeline.trigger.assert_called_once_with()


def test_trigger_unpublished_removal_root_rebuild_fails(mocker, unpublish_api_mock):
    """trigger_unpublished_removal should take the site down even if rebuilding the root website fails"""
    root_website = WebsiteFactory.create(name="ocw-www")
    site = WebsiteFactory.create()
    WebsiteContentFactory.create(
        website=root_website,
        type="website",
        title=site.title,
        dirpath=WEBSITE_LISTING_DIRPATH,
        filename=site.short_id,
        is_page_content=True,
    )
    mock_site_pipeline = unpublish_api_mock.get_site_pipeline.return_value
    mock_site_pipeline.trigger_pipeline_build.side_effect = HTTPError("no pipeline")
    mock_rerun = mocker.patch("content_sync.tasks.rerun_unpublished_removal")
    with pytest.raises(HTTPError):
        tasks.trigger_unpublished_removal(site.name)
    mock_rerun.delay.assert_called_once_with(site.name)
    mock_site_pipeline.pause_pipeline.assert_any_call(VERSION_LIVE)
    removal_pipeline = unpublish_api_mock.get_unpublished_removal_pipeline.return_value
    removal_pipeline.unpause.assert_called_once_with()
    removal_pipeline.trigger.assert_called_once_with()
    assert unpublish_api_mock.get_site_pipeline.call_args_list == [
        mocker.call(site),
        mocker.call(root_website),
    ]
    mock_site_pipeline.trigger_pipeline_build.assert_called_once_with(VERSION_DRAFT)
    assert not WebsiteContent.objects.filter(website=root_website).exists()


def test_rerun_unpublished_removal(unpublish_api_mock):
    """rerun_unpublished_removal should list the site for removal again and trigger the removal"""
    removed_on = now_in_utc() - timedelta(hours=1)
    site = WebsiteFactory.create(
        unpublish_status=PUBLISH_STATUS_SUCCEEDED,
        unpublish_status_updated_on=removed_on,
    )
    unpublish_api_mock.get_site_pipeline.return_value.has_running_build.return_value = (
        False
    )
    removal_pipeline = unpublish_api_mock.get_unpublished_removal_pipeline.return_value
    removal_pipeline.has_unfinished_build.return_value = False
    tasks.rerun_unpublished_removal(site.name)
    site.refresh_from_db()
    assert site.unpublish_status == PUBLISH_STATUS_NOT_STARTED
    assert site.unpublish_status_updated_on > removed_on
    removal_pipeline.unpause.assert_called_once_with()
    removal_pipeline.trigger.assert_called_once_with()


def test_rerun_unpublished_removal_waits_for_unfinished_removal(unpublish_api_mock):
    """rerun_unpublished_removal should retry while a removal build is pending or running"""
    site = WebsiteFactory.create(unpublish_status=PUBLISH_STATUS_SUCCEEDED)
    unpublish_api_mock.get_site_pipeline.return_value.has_running_build.return_value = (
        False
    )
    removal_pipeline = unpublish_api_mock.get_unpublished_removal_pipeline.return_value
    removal_pipeline.has_unfinished_build.return_value = True
    with pytest.raises(Retry):
        tasks.rerun_unpublished_removal(site.name)
    site.refresh_from_db()
    assert site.unpublish_status == PUBLISH_STATUS_SUCCEEDED
    removal_pipeline.trigger.assert_not_called()


def test_rerun_unpublished_removal_waits_for_site_builds(unpublish_api_mock):
    """rerun_unpublished_removal should retry while a live build of the site is running"""
    site = WebsiteFactory.create(unpublish_status=PUBLISH_STATUS_SUCCEEDED)
    unpublish_api_mock.get_site_pipeline.return_value.has_running_build.return_value = (
        True
    )
    removal_pipeline = unpublish_api_mock.get_unpublished_removal_pipeline.return_value
    removal_pipeline.has_unfinished_build.return_value = False
    with pytest.raises(Retry):
        tasks.rerun_unpublished_removal(site.name)
    site.refresh_from_db()
    assert site.unpublish_status == PUBLISH_STATUS_SUCCEEDED
    removal_pipeline.trigger.assert_not_called()


def test_rerun_unpublished_removal_concourse_error(mocker, unpublish_api_mock):
    """rerun_unpublished_removal should retry when Concourse cannot tell whether a build is running"""
    site = WebsiteFactory.create(unpublish_status=PUBLISH_STATUS_SUCCEEDED)
    error = HTTPError("503")
    unpublish_api_mock.get_site_pipeline.return_value.has_running_build.side_effect = (
        error
    )
    mock_retry = mocker.patch.object(
        tasks.rerun_unpublished_removal, "retry", side_effect=Retry
    )
    with pytest.raises(Retry):
        tasks.rerun_unpublished_removal(site.name)
    mock_retry.assert_called_once_with(exc=error, countdown=60)
    removal_pipeline = unpublish_api_mock.get_unpublished_removal_pipeline.return_value
    removal_pipeline.trigger.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [HTTPError("503"), RequestsConnectionError("refused"), Timeout("timed out")],
)
@pytest.mark.parametrize("failing_call", ["unpause", "trigger"])
def test_rerun_unpublished_removal_start_error(
    mocker, unpublish_api_mock, failing_call, error
):
    """rerun_unpublished_removal should retry when Concourse fails to start the removal, with or without a response"""
    site = WebsiteFactory.create(unpublish_status=PUBLISH_STATUS_SUCCEEDED)
    unpublish_api_mock.get_site_pipeline.return_value.has_running_build.return_value = (
        False
    )
    removal_pipeline = unpublish_api_mock.get_unpublished_removal_pipeline.return_value
    removal_pipeline.has_unfinished_build.return_value = False
    getattr(removal_pipeline, failing_call).side_effect = error
    mock_retry = mocker.patch.object(
        tasks.rerun_unpublished_removal, "retry", side_effect=Retry
    )
    with pytest.raises(Retry):
        tasks.rerun_unpublished_removal(site.name)
    mock_retry.assert_called_once_with(exc=error, countdown=60)


@pytest.mark.parametrize(
    ("retries", "countdown"),
    [(0, 60), (1, 120), (2, 240), (3, 480), (4, 960), (5, 1920), (9, 1920)],
)
def test_rerun_unpublished_removal_backs_off(
    mocker, unpublish_api_mock, retries, countdown
):
    """rerun_unpublished_removal should wait longer before each retry while a build is running"""
    site = WebsiteFactory.create(unpublish_status=PUBLISH_STATUS_SUCCEEDED)
    unpublish_api_mock.get_site_pipeline.return_value.has_running_build.return_value = (
        True
    )
    mock_retry = mocker.patch.object(
        tasks.rerun_unpublished_removal, "retry", side_effect=Retry
    )
    tasks.rerun_unpublished_removal.push_request(retries=retries)
    try:
        with pytest.raises(Retry):
            tasks.rerun_unpublished_removal.run(site.name)
    finally:
        tasks.rerun_unpublished_removal.pop_request()
    mock_retry.assert_called_once_with(countdown=countdown)


def test_rerun_unpublished_removal_waits_about_three_hours():
    """The retries of rerun_unpublished_removal should add up to about 3 hours"""
    task = tasks.rerun_unpublished_removal
    assert task.max_retries == 10
    # 1 + 2 + 4 + 8 + 16 + 5 * 32 minutes
    assert (
        sum(
            tasks.rerun_unpublished_removal_countdown(retries)
            for retries in range(task.max_retries)
        )
        == 191 * 60
    )


def test_rerun_unpublished_removal_republished_site(unpublish_api_mock):
    """rerun_unpublished_removal should leave a site alone once it has been published again"""
    site = WebsiteFactory.create(unpublish_status=None)
    tasks.rerun_unpublished_removal(site.name)
    site.refresh_from_db()
    assert site.unpublish_status is None
    unpublish_api_mock.get_site_pipeline.assert_not_called()
    unpublish_api_mock.get_unpublished_removal_pipeline.assert_not_called()


def test_update_websites_in_root_website(mocker, settings):
    """Rebuild listings and attribute the Git commit to the active Studio user."""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    settings.FEATURES = {**settings.FEATURES, features.GIT_ANONYMOUS_COMMITS: False}
    mocker.patch("content_sync.apis.github.get_token")
    github = mocker.patch("content_sync.apis.github.Github").return_value
    org = github.get_organization.return_value
    repo = org.get_repo.return_value
    commit_user = UserFactory.create()
    root_website = WebsiteFactory.create(name="ocw-www")
    WebsiteFactory.create_batch(2, draft_publish_date=None, publish_date=None)
    published_sites = WebsiteFactory.create_batch(
        4,
        has_unpublished_live=False,
        has_unpublished_draft=False,
        live_publish_status=PUBLISH_STATUS_SUCCEEDED,
        draft_publish_status=PUBLISH_STATUS_SUCCEEDED,
        latest_build_id_live=1,
        latest_build_id_draft=2,
    )
    unrelated_content = []
    for site in published_sites:
        WebsiteContentFactory.create(website=site, type="sitemetadata")
        unrelated_content.append(
            WebsiteContentFactory.create(
                website=site, type="page", filename=site.short_id
            )
        )
    call_command("update_websites_in_root_website", user=commit_user.email)

    website_content = WebsiteContent.objects.filter(
        website=root_website, type="website"
    )
    assert website_content.count() == 4
    assert all(listing.content_sync_state.is_synced for listing in website_content)
    assert WebsiteContent.objects.filter(
        id__in=[content.id for content in unrelated_content], type="page"
    ).count() == len(unrelated_content)
    org.get_repo.assert_called_once_with(root_website.short_id)
    repo.create_git_commit.assert_called_once()
    commit = repo.create_git_commit.call_args.kwargs
    for field in ("author", "committer"):
        assert commit[field]._identity == {  # noqa: SLF001
            "name": commit_user.name,
            "email": commit_user.email,
        }


def _root_listing(root, filename):
    """Create a listing in the root website's listing directory."""
    return WebsiteContentFactory.create(
        website=root, type="website", dirpath=WEBSITE_LISTING_DIRPATH, filename=filename
    )


def test_update_websites_in_root_website_filters_listings(api_mock, settings, capsys):
    """Only create, update, and sync listings selected by name or short ID."""
    root = WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME)
    commit_user = UserFactory.create()
    sites = WebsiteFactory.create_batch(4, published=True)
    new, existing, excluded, other = sites
    for site in sites:
        WebsiteContentFactory.create(website=site, type="sitemetadata")
    current = _root_listing(root, existing.short_id)
    untouched = _root_listing(root, excluded.short_id)
    page = WebsiteContentFactory.create(
        website=other, type="page", filename=new.short_id
    )
    state = untouched.content_sync_state
    state.current_checksum = "unchanged"
    state.save()

    call_command(
        "update_websites_in_root_website",
        "--filter",
        f"{new.name}, {existing.short_id}, {excluded.name}",
        "--exclude",
        excluded.short_id,
        user=commit_user.email,
    )

    current.refresh_from_db()
    assert current.title == existing.title
    assert current.content_sync_state.current_checksum == current.calculate_checksum()
    created = root.websitecontent_set.get(filename=new.short_id)
    assert set(root.websitecontent_set.all()) == {created, current, untouched}
    assert WebsiteContent.objects.get(pk=untouched.pk).title == untouched.title
    state.refresh_from_db()
    assert state.current_checksum == "unchanged"
    assert WebsiteContent.objects.get(pk=page.pk).website == other
    sync = api_mock.get_sync_backend.return_value.sync_all_content_to_backend
    assert set(sync.call_args.kwargs["query_set"]) == {created, current}
    assert sync.call_args.kwargs["commit_user"] == commit_user
    assert "Websites matching the filters: 2" in capsys.readouterr().out


@pytest.mark.parametrize("soft_deleted", [False, True])
def test_update_websites_in_root_website_ignores_filename_collisions(
    api_mock, settings, soft_deleted
):
    """Skip unrelated content and pending deletions that share a listing's filename."""
    root = WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME)
    site = WebsiteFactory.create(published=True)
    WebsiteContentFactory.create(website=site, type="sitemetadata")
    unrelated = [
        WebsiteContentFactory.create(
            website=website,
            type=content_type,
            dirpath=dirpath,
            filename=site.short_id,
            is_page_content=True,
        )
        for website, content_type, dirpath in (
            (root, "page", "content/pages"),
            (root, "website", "content/archive"),
            (site, "website", WEBSITE_LISTING_DIRPATH),
        )
    ]
    rows = WebsiteContent.all_objects.filter(pk__in=[item.pk for item in unrelated])
    if soft_deleted:
        rows.delete()
    states = ContentSyncState.objects.filter(content__in=rows)
    states.update(current_checksum="unchanged")
    before = list(rows.order_by("pk").values())

    tasks.update_websites_in_root_website()

    assert list(rows.order_by("pk").values()) == before
    assert states.filter(current_checksum="unchanged").count() == len(unrelated)
    listing = root.websitecontent_set.get(dirpath=WEBSITE_LISTING_DIRPATH)
    assert (listing.type, listing.filename) == ("website", site.short_id)
    sync = api_mock.get_sync_backend.return_value.sync_all_content_to_backend
    assert list(sync.call_args.kwargs["query_set"]) == [listing]


def test_update_websites_in_root_website_restores_deleted_listing(api_mock, settings):
    """Restore a publishable site's soft-deleted listing instead of duplicating it."""
    root = WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME)
    commit_user = UserFactory.create()
    site = WebsiteFactory.create(published=True)
    WebsiteContentFactory.create(website=site, type="sitemetadata")
    deleted = _root_listing(root, site.short_id)
    deleted.delete()

    tasks.update_websites_in_root_website(
        commit_user_id=commit_user.pk, website_short_ids=[site.short_id]
    )

    listing = WebsiteContent.all_objects.get(website=root)
    assert listing.pk == deleted.pk
    assert listing.deleted is None
    assert listing.title == site.title
    assert listing.content_sync_state.current_checksum == listing.calculate_checksum()
    sync = api_mock.get_sync_backend.return_value.sync_all_content_to_backend
    assert list(sync.call_args.kwargs["query_set"]) == [listing]
    assert sync.call_args.kwargs["commit_user"] == commit_user


@pytest.mark.parametrize("option", ["--filter-json", "--exclude"])
def test_update_websites_in_root_website_filters_stale_listings(
    api_mock, settings, tmp_path, option
):
    """Only remove and sync selected stale listings, even with no publishable sites."""
    root = WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME)
    selected, other = WebsiteFactory.create_batch(
        2, unpublish_status=PUBLISH_STATUS_SUCCEEDED
    )
    stale = _root_listing(root, selected.short_id)
    untouched = _root_listing(root, other.short_id)
    orphan = _root_listing(root, "orphan")
    _root_listing(root, "pending-deletion").delete()
    value = other.name
    if option == "--filter-json":
        path = tmp_path / "sites.json"
        path.write_text(json.dumps([selected.name]))
        value = str(path)

    call_command(
        "update_websites_in_root_website", option, value, user=root.owner.email
    )

    assert set(root.websitecontent_set.all()) == {untouched, orphan}
    assert WebsiteContent.deleted_objects.filter(pk=stale.pk).exists()
    sync = api_mock.get_sync_backend.return_value.sync_all_content_to_backend
    assert set(sync.call_args.kwargs["query_set"]) == {stale}


@pytest.mark.parametrize(
    ("option", "value"),
    [("--filter", "missing"), ("--filter", ""), ("--filter-json", "[]")],
)
def test_update_websites_in_root_website_no_matches(
    api_mock, settings, tmp_path, option, value
):
    """Empty or unmatched filters must never trigger a full rebuild."""
    root = WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME)
    site = WebsiteFactory.create(published=True)
    WebsiteContentFactory.create(website=site, type="sitemetadata")
    listing = _root_listing(root, "orphan")
    if option == "--filter-json":
        path = tmp_path / "empty.json"
        path.write_text(value)
        value = str(path)

    call_command(
        "update_websites_in_root_website", option, value, user=root.owner.email
    )

    assert list(root.websitecontent_set.all()) == [listing]
    api_mock.get_sync_backend.assert_not_called()


@pytest.mark.parametrize("user", [None, "unknown@example.com", "inactive@example.com"])
def test_update_websites_in_root_website_rejects_invalid_user(api_mock, mocker, user):
    """Reject missing, unknown, and inactive users before queuing the rebuild."""
    UserFactory.create(email="inactive@example.com", is_active=False)
    delay = mocker.patch.object(tasks.update_websites_in_root_website, "delay")

    with pytest.raises(CommandError, match="existing active Studio user"):
        call_command("update_websites_in_root_website", user=user)

    delay.assert_not_called()


def test_update_websites_in_root_website_without_backend(settings):
    """Allow a rebuild without an active Studio user when Git sync is disabled."""
    settings.CONTENT_SYNC_BACKEND = None

    call_command("update_websites_in_root_website")


def test_update_websites_in_root_website_rechecks_user_in_worker(api_mock, settings):
    """Reject a Studio user deactivated before the worker updates listings."""
    commit_user = UserFactory.create(is_active=False)
    listing = WebsiteContentFactory.create(
        website=WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME),
        type="website",
        dirpath=WEBSITE_LISTING_DIRPATH,
    )

    with pytest.raises(User.DoesNotExist):
        tasks.update_websites_in_root_website(commit_user_id=commit_user.pk)

    assert WebsiteContent.objects.filter(pk=listing.pk).exists()
    api_mock.get_sync_backend.assert_not_called()


def test_update_websites_in_root_website_removes_only_stale_listings(
    api_mock, settings
):
    """
    The update_websites_in_root_website task should remove the root website's listings
    for sites that are no longer publishable, and leave all other content alone
    """
    settings.OCW_TEST_SITE_SLUGS = ["ocw-ci-test-course"]
    root_website = WebsiteFactory.create(name="ocw-www")
    test_site = WebsiteFactory.create(name="ocw-ci-test-course", published=True)
    test_site_listing = WebsiteContentFactory.create(
        website=root_website,
        type="website",
        dirpath=WEBSITE_LISTING_DIRPATH,
        filename=test_site.short_id,
    )
    root_page = WebsiteContentFactory.create(website=root_website, type="page")
    published_site = WebsiteFactory.create(published=True)
    never_published_site = WebsiteFactory.create(
        publish_date=None, draft_publish_date=None
    )
    unpublished_site = WebsiteFactory.create(unpublish_status=PUBLISH_STATUS_SUCCEEDED)
    download_disabled_site = WebsiteFactory.create(published=True)
    WebsiteContentFactory.create(website=published_site, type="sitemetadata")
    WebsiteContentFactory.create(
        website=download_disabled_site,
        type="sitemetadata",
        metadata={"hide_download": True},
    )
    unpublishable_content = [
        WebsiteContentFactory.create(website=site, type="page")
        for site in (never_published_site, unpublished_site, download_disabled_site)
    ]
    published_listing, *stale_listings = [
        WebsiteContentFactory.create(
            website=root_website,
            type="website",
            dirpath=WEBSITE_LISTING_DIRPATH,
            filename=site.short_id,
        )
        for site in (published_site, unpublished_site, download_disabled_site)
    ]

    tasks.update_websites_in_root_website()

    assert WebsiteContent.objects.filter(id=root_page.id).exists()
    assert WebsiteContent.objects.filter(
        id__in=[content.id for content in unpublishable_content]
    ).count() == len(unpublishable_content)
    website_content = WebsiteContent.objects.filter(
        website=root_website, type="website"
    )
    assert set(website_content) == {published_listing, test_site_listing}
    assert WebsiteContent.deleted_objects.filter(
        id__in=[listing.id for listing in stale_listings]
    ).count() == len(stale_listings)
    mock_backend = api_mock.get_sync_backend.return_value
    upserted_content = mock_backend.sync_all_content_to_backend.call_args[1][
        "query_set"
    ]
    assert set(upserted_content) == {
        published_listing,
        test_site_listing,
        *stale_listings,
    }


def test_update_website_in_root_website(api_mock, mocker):
    """
    The update_website_in_root_website task should update or create a single WebsiteContent objects of type website, tied to the root website

    It should not touch websites that have not been published or have been unpublished
    """
    root_website = WebsiteFactory.create(name="ocw-www")
    published_site = WebsiteFactory.create(
        name="published-site",
        has_unpublished_live=False,
        has_unpublished_draft=False,
        live_publish_status=PUBLISH_STATUS_SUCCEEDED,
        draft_publish_status=PUBLISH_STATUS_SUCCEEDED,
        latest_build_id_live=1,
        latest_build_id_draft=2,
    )
    unpublished_site = WebsiteFactory.create(name="unpublished-site")
    WebsiteContentFactory.create(website=published_site, type="sitemetadata")
    WebsiteContentFactory.create(website=published_site, type="page")
    # Assume this content has been published for testing purposes
    root_website.has_unpublished_draft = False
    root_website.has_unpublished_live = False
    root_website.save()
    for version in [VERSION_DRAFT, VERSION_LIVE]:
        tasks.update_website_in_root_website(published_site, version)
        tasks.update_website_in_root_website(unpublished_site, version)
    website_content = WebsiteContent.objects.filter(
        website=root_website, type="website"
    )
    assert website_content.count() == 1
    api_mock.get_sync_backend.assert_has_calls([mocker.call(website=root_website)])
    mock_backend = api_mock.get_sync_backend.return_value
    for call in mock_backend.sync_all_content_to_backend.call_args_list:
        content = call[1]["query_set"].first()
        assert content in website_content
    api_mock.publish_website.assert_called_once_with(
        root_website.name,
        VERSION_DRAFT,
        trigger_pipeline=False,
        commit_user=None,
        query_set=None,
    )


def test_remove_website_in_root_website(api_mock):
    """
    The remove_website_in_root_website task should remove a single WebsiteContent objects of type website, tied to the root website
    """
    root_website = WebsiteFactory.create(name="ocw-www")
    published_site = WebsiteFactory.create(
        name="published-site",
        has_unpublished_live=False,
        has_unpublished_draft=False,
        live_publish_status=PUBLISH_STATUS_SUCCEEDED,
        draft_publish_status=PUBLISH_STATUS_SUCCEEDED,
        latest_build_id_live=1,
        latest_build_id_draft=2,
    )
    WebsiteContentFactory.create(website=published_site, type="sitemetadata")
    # Assume this content has been published for testing purposes
    root_website.has_unpublished_draft = False
    root_website.has_unpublished_live = False
    root_website.save()
    for version in [VERSION_DRAFT, VERSION_LIVE]:
        tasks.update_website_in_root_website(published_site, version)
    website_content = WebsiteContent.objects.filter(
        website=root_website, type="website"
    )
    assert website_content.count() == 1
    assert tasks.remove_website_in_root_website(published_site) is True
    assert website_content.count() == 0
    api_mock.get_sync_backend.assert_any_call(website=root_website)
    api_mock.get_sync_backend.return_value.sync_all_content_to_backend.assert_any_call()


def test_remove_website_in_root_website_already_removed(api_mock):
    """remove_website_in_root_website should do nothing if the listing is already gone"""
    WebsiteFactory.create(name="ocw-www")
    website = WebsiteFactory.create()
    assert tasks.remove_website_in_root_website(website) is False
    api_mock.get_sync_backend.assert_not_called()
    api_mock.get_site_pipeline.assert_not_called()


@fixture
def archive_buckets(settings, make_bucket, storage):
    """Create the bucket archive videos come from, and the ones they go to"""
    return SimpleNamespace(
        source=make_bucket("archive-bucket"),
        online=[
            storage,
            make_bucket(settings.AWS_PREVIEW_BUCKET_NAME),
            make_bucket(settings.AWS_PUBLISH_BUCKET_NAME),
        ],
        offline=[
            make_bucket(settings.AWS_OFFLINE_PREVIEW_BUCKET_NAME),
            make_bucket(settings.AWS_OFFLINE_PUBLISH_BUCKET_NAME),
        ],
    )


def _site_with_archive_video(domain_prefix="https://archive.org/download/"):
    """Create a website with a resource whose video is on archive.org"""
    website = WebsiteFactory.create()
    WebsiteContentFactory.create(
        website=website,
        type="resource",
        metadata={
            "video_files": {
                "archive_url": f"{domain_prefix}{website.name}/test_video.mp4"
            }
        },
    )
    return website


def test_backpopulate_archive_videos_batch_with_a_changing_video(
    archive_buckets, s3_requests
):
    """A video that changes while it is copied should fail the task"""
    website = _site_with_archive_video()
    # Only a file over 8 MB is copied in parts, which is when S3 notices a change
    archive_buckets.source.put(f"{website.name}/test_video.mp4", bytes(9 * 1024 * 1024))
    s3_requests.refuse("UploadPartCopy", code="PreconditionFailed")
    with pytest.raises(S3CopyFailedError):
        tasks.backpopulate_archive_videos_batch(
            archive_buckets.source.name, "", [website.name]
        )


@pytest.mark.parametrize(
    "prefix", ["a/prefix", "a/prefix/", "/a/prefix", "/a/prefix/", ""]
)
def test_backpopulate_archive_videos_batch(archive_buckets, prefix):
    """backpopulate_archive_videos_batch should copy each video to every site bucket"""
    websites = [
        _site_with_archive_video(domain_prefix)
        for domain_prefix in (
            "http://archive.org/download/",
            "https://archive.org/download/",
            "http://www.archive.org/download/",
            "https://ia800303.us.archive.org/download/",
        )
    ]
    source_prefix = f"{prefix.strip('/')}/".lstrip("/")
    for website in websites:
        archive_buckets.source.put(
            f"{source_prefix}{website.name}/test_video.mp4",
            website.name.encode(),
            ContentType="video/mp4",
        )

    result = tasks.backpopulate_archive_videos_batch(
        archive_buckets.source.name, prefix, [website.name for website in websites]
    )

    assert result is True
    for buckets, folder in (
        (archive_buckets.online, ""),
        (archive_buckets.offline, "static_resources/"),
    ):
        videos = {
            f"{website.url_path}/{folder}test_video.mp4": website.name.encode()
            for website in websites
        }
        for bucket in buckets:
            assert bucket.contents() == videos
            assert all(bucket.is_public(key) for key in videos)
            assert {bucket.head(key)["ContentType"] for key in videos} == {"video/mp4"}


def test_backpopulate_archive_videos_batch_reports_missing_videos(archive_buckets):
    """A video missing from the source bucket is reported and the rest are copied"""
    missing, present = _site_with_archive_video(), _site_with_archive_video()
    archive_buckets.source.put(f"{present.name}/test_video.mp4")

    result = tasks.backpopulate_archive_videos_batch(
        archive_buckets.source.name, "", [missing.name, present.name]
    )

    assert result == (
        f"Could not find {missing.name}/test_video.mp4 in {archive_buckets.source.name}"
    )
    for bucket in archive_buckets.online:
        assert bucket.keys() == {f"{present.url_path}/test_video.mp4"}
    for bucket in archive_buckets.offline:
        assert bucket.keys() == {f"{present.url_path}/static_resources/test_video.mp4"}


def test_backpopulate_archive_videos_batch_survives_a_failed_copy(
    archive_buckets, s3_requests
):
    """A video that changes while it is copied is reported and the rest are copied"""
    changing, present = _site_with_archive_video(), _site_with_archive_video()
    # Only a file over 8 MB is copied in parts, which is when S3 notices a change
    archive_buckets.source.put(
        f"{changing.name}/test_video.mp4", bytes(9 * 1024 * 1024)
    )
    archive_buckets.source.put(f"{present.name}/test_video.mp4")
    s3_requests.refuse("UploadPartCopy", code="PreconditionFailed")

    result = tasks.backpopulate_archive_videos_batch(
        archive_buckets.source.name, "", [changing.name, present.name]
    )

    assert f"{changing.name}/test_video.mp4" in result
    for bucket in archive_buckets.online:
        assert bucket.keys() == {f"{present.url_path}/test_video.mp4"}


@pytest.mark.parametrize("prefix", ["/a/prefix", ""])
@pytest.mark.parametrize(("chunk_size", "chunks"), [[3, 1], [2, 2]])  # noqa: PT007
def test_backpopulate_archive_videos(  # pylint:disable=too-many-arguments, unused-argument
    mocker, mocked_celery, prefix, chunk_size, chunks
):
    """backpopulate_archive_videos calls backpopulate_archive_videos_batch with correct arguments"""
    test_bucket_name = "test_bucket"
    websites = WebsiteFactory.create_batch(3)
    website_names = sorted([website.name for website in websites])
    mock_batch = mocker.patch("content_sync.tasks.backpopulate_archive_videos_batch.s")
    with pytest.raises(TabError):
        tasks.backpopulate_archive_videos.delay(
            test_bucket_name,
            prefix,
            website_names,
            chunk_size=chunk_size,
        )
    mock_batch.assert_any_call(
        test_bucket_name,
        prefix,
        website_names[0:chunk_size],
    )
    if chunks > 1:
        mock_batch.assert_any_call(
            test_bucket_name,
            prefix,
            website_names[chunk_size:],
        )
