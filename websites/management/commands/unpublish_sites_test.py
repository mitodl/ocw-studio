"""Tests for the unpublish_sites management command"""  # noqa: INP001

from io import StringIO

import pytest
from django.core.management import call_command

from content_sync.api import get_sync_backend
from content_sync.constants import VERSION_LIVE, WEBSITE_LISTING_DIRPATH
from main import features
from users.factories import UserFactory
from websites.constants import CONTENT_TYPE_WEBSITE, PUBLISH_STATUS_NOT_STARTED
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
)
from websites.management.commands import unpublish_sites
from websites.models import WebsiteContent

pytestmark = pytest.mark.django_db


@pytest.fixture
def github_repo(mocker, settings):
    """Use the GitHub backend with a mocked repository."""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    settings.FEATURES = {**settings.FEATURES, features.GIT_ANONYMOUS_COMMITS: False}
    mocker.patch("content_sync.apis.github.get_token")
    github = mocker.patch("content_sync.apis.github.Github").return_value
    return github.get_organization.return_value.get_repo.return_value


@pytest.mark.parametrize("is_default_theme_site", [True, False])
def test_unpublish_sites_pauses_live_pipelines(
    mocker, settings, is_default_theme_site, github_repo
):
    """Pause live pipelines and commit the listing removal as the active Studio user."""
    settings.CONTENT_SYNC_PIPELINE_BACKEND = "concourse"
    settings.OCW_DEFAULT_COURSE_THEME = "ocw-course-v2"
    settings.OCW_EXTRA_COURSE_THEMES = ["ocw-course-v3"]
    mock_get_site_pipeline = mocker.patch("content_sync.api.get_site_pipeline")
    mock_get_removal_pipeline = mocker.patch(
        "content_sync.api.get_unpublished_removal_pipeline"
    )
    mock_update_mass_builds = mocker.patch(
        "websites.management.commands.unpublish_sites.update_mass_build_pipelines_on_publish"
    )
    calls = []
    mock_get_removal_pipeline.return_value.trigger.side_effect = lambda: calls.append(
        "trigger"
    )
    mock_rerun = mocker.patch(
        "websites.management.commands.unpublish_sites.rerun_unpublished_removal"
    )
    mock_rerun.delay.side_effect = lambda *_: calls.append("rerun")
    user = UserFactory.create()
    website = WebsiteFactory.create(
        published=True,
        starter=WebsiteStarterFactory.create(slug="ocw-course-v2")
        if is_default_theme_site
        else WebsiteStarterFactory.create(),
    )
    root_website = WebsiteFactory.create(name=settings.ROOT_WEBSITE_NAME)
    listing = WebsiteContentFactory.create(
        website=root_website,
        title=website.title,
        type=CONTENT_TYPE_WEBSITE,
        dirpath=WEBSITE_LISTING_DIRPATH,
        filename=website.short_id,
        is_page_content=True,
        updated_by=root_website.owner,
    )
    unrelated_listing = WebsiteContentFactory.create(
        website=root_website,
        type=CONTENT_TYPE_WEBSITE,
        dirpath=WEBSITE_LISTING_DIRPATH,
        is_page_content=True,
        updated_by=root_website.owner,
    )
    get_sync_backend(root_website).sync_all_content_to_backend()
    unrelated_listing.title = "Pending root edit"
    unrelated_listing.save(update_fields=["title"])
    github_repo.reset_mock()

    call_command("unpublish_sites", filter=website.name, user=user.email)

    website.refresh_from_db()
    assert website.unpublish_status == PUBLISH_STATUS_NOT_STARTED
    assert website.last_unpublished_by == user
    assert not WebsiteContent.all_objects.filter(pk=listing.pk).exists()
    unrelated_listing.refresh_from_db()
    assert not unrelated_listing.content_sync_state.is_synced
    github_repo.create_git_commit.assert_called_once()
    commit = github_repo.create_git_commit.call_args.kwargs
    for field in ("author", "committer"):
        assert commit[field]._identity == {"name": user.name, "email": user.email}  # noqa: SLF001
    (removed_entry,) = github_repo.create_git_tree.call_args.args[0]
    deletion = removed_entry._identity  # noqa: SLF001
    assert deletion["path"] == f"{WEBSITE_LISTING_DIRPATH}/{website.short_id}.md"
    assert deletion["sha"] is None
    paused = [
        call.args[0]
        for call in mock_get_site_pipeline.return_value.pause_pipeline.call_args_list
    ]
    assert paused == (
        [VERSION_LIVE, f"{VERSION_LIVE}-ocw-course-v3"]
        if is_default_theme_site
        else [VERSION_LIVE]
    )
    mock_update_mass_builds.delay.assert_called_once_with(
        version=VERSION_LIVE, website_pk=website.pk, both_versions=True
    )
    mock_get_removal_pipeline.return_value.trigger.assert_called_once_with()
    mock_rerun.delay.assert_called_once_with(website.name)
    assert calls == ["trigger", "rerun"]


@pytest.mark.parametrize("user", ["unknown@example.com", "inactive@example.com"])
def test_unpublish_sites_rejects_invalid_user(mocker, user):
    """Report an invalid user on stderr before updating the site or running tasks."""
    UserFactory.create(email="inactive@example.com", is_active=False)
    website = WebsiteFactory.create(published=True)
    api = mocker.patch.object(unpublish_sites, "api")
    remove_listing = mocker.patch.object(
        unpublish_sites, "remove_website_in_root_website"
    )
    mass_builds = mocker.patch.object(
        unpublish_sites.update_mass_build_pipelines_on_publish, "delay"
    )
    rerun = mocker.patch.object(unpublish_sites.rerun_unpublished_removal, "delay")
    stderr = StringIO()

    call_command("unpublish_sites", filter=website.name, user=user, stderr=stderr)

    assert stderr.getvalue() == (
        "--user must be the email address of an existing active Studio user.\n"
    )
    website.refresh_from_db()
    assert website.unpublish_status is None
    assert website.last_unpublished_by is None
    api.pause_live_site_pipelines.assert_not_called()
    api.get_unpublished_removal_pipeline.assert_not_called()
    remove_listing.assert_not_called()
    mass_builds.assert_not_called()
    rerun.assert_not_called()
