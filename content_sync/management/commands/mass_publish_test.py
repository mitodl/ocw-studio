"""Tests for the mass_publish management command."""  # noqa: INP001

import pytest
from django.core.management import CommandError, call_command

from content_sync import tasks
from content_sync.constants import VERSION_DRAFT, VERSION_LIVE
from users.factories import UserFactory
from websites.constants import STARTER_SOURCE_GITHUB
from websites.factories import WebsiteFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def publishing_settings(settings):
    """Enable Git and pipeline publishing."""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    settings.CONTENT_SYNC_PIPELINE_BACKEND = "concourse"


@pytest.mark.parametrize("email", [None, "unknown@example.com", "inactive@example.com"])
def test_invalid_user_prevents_dispatch(mocker, email):
    """Reject missing, unknown and inactive users before scheduling any tasks."""
    UserFactory.create(email="inactive@example.com", is_active=False)
    delay = mocker.patch.object(tasks.publish_websites, "delay")
    args = ["--user", email] if email else []

    with pytest.raises(CommandError, match="existing active Studio user"):
        call_command("mass_publish", VERSION_DRAFT, *args)

    delay.assert_not_called()


def test_no_publish_without_pipeline_backend(mocker, settings):
    """Without a pipeline backend, skip user validation and task dispatch."""
    settings.CONTENT_SYNC_PIPELINE_BACKEND = None
    delay = mocker.patch.object(tasks.publish_websites, "delay")

    call_command("mass_publish", VERSION_LIVE)

    delay.assert_not_called()


def test_dispatch_without_sync_backend(mocker, settings):
    """Without Git sync, the command still queues the task without a commit user."""
    settings.CONTENT_SYNC_BACKEND = None
    delay = mocker.patch.object(tasks.publish_websites, "delay")
    delay.return_value.get.return_value = [True]

    call_command("mass_publish", VERSION_LIVE)

    delay.assert_called_once()
    assert delay.call_args.kwargs["commit_user_id"] is None


@pytest.mark.parametrize(
    ("version", "no_mass_build"), [(VERSION_DRAFT, False), (VERSION_LIVE, True)]
)
@pytest.mark.parametrize("prepublish", [True, False])
def test_publish_dispatch(mocker, version, no_mass_build, prepublish):
    """Pass the commit user ID and publishing options in both build modes."""
    user = UserFactory.create()
    site = WebsiteFactory.create(starter__source=STARTER_SOURCE_GITHUB)
    mocker.patch("builtins.input", return_value="y")
    delay = mocker.patch.object(tasks.publish_websites, "delay")
    delay.return_value.get.return_value = [True]
    args = ["--filter", site.short_id, "--chunks", "1"]
    if no_mass_build:
        args.append("--no-mass-build")
    if prepublish:
        args.append("--prepublish")

    call_command("mass_publish", version, "--user", user.email, *args)

    delay.assert_called_once_with(
        [site.name],
        version,
        chunk_size=1,
        prepublish=prepublish,
        no_mass_build=no_mass_build,
        sync_with_delete=False,
        commit_user_id=user.pk,
    )
