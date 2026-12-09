"""Tests for moving misplaced S3 keys and syncing the repaired content."""

from io import StringIO
from unittest.mock import DEFAULT

import boto3
import pytest
from botocore.exceptions import ClientError
from django.core.management import CommandError, call_command
from django.test import TestCase
from moto import mock_aws

from content_sync.serializers import serialize_content_to_file
from gdrive_sync.factories import DriveFileFactory
from users.factories import UserFactory
from websites.constants import CONTENT_TYPE_RESOURCE, RESOURCE_TYPE_VIDEO
from websites.factories import WebsiteContentFactory, WebsiteFactory
from websites.site_config_api import SiteConfig

pytestmark = pytest.mark.django_db

BUCKET = "misplaced-s3-key-repairs"


@pytest.fixture
def s3(mocker, settings):
    """Create a bucket and use the client for the command's S3 operations."""
    settings.AWS_STORAGE_BUCKET_NAME = BUCKET
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        mocker.patch(
            "gdrive_sync.management.commands.move_misplaced_s3_keys.get_boto3_client",
            return_value=client,
        )
        yield client


@pytest.fixture
def sync_task(mocker, settings):
    """Enable the Git backend and capture each queued website sync."""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    return mocker.patch(
        "gdrive_sync.management.commands.move_misplaced_s3_keys.sync_website_content.delay"
    )


def _drive_file(site, filename="lecture.pdf"):
    prefix = site.starter.config["root-url-path"].rstrip("/")
    return DriveFileFactory.create(
        website=site,
        mime_type="application/pdf",
        s3_key=f"{prefix}/{site.short_id}/{filename}",
    )


def _run_move(**options):
    with TestCase.captureOnCommitCallbacks(execute=True):
        call_command("move_misplaced_s3_keys", **options)


@pytest.mark.parametrize(
    "field", ["video_captions_resources", "video_transcript_resources"]
)
def test_syncs_the_moved_file_and_dependent_video(s3, sync_task, field):
    """Keep the repair in its own site and regenerate video front matter."""
    site = WebsiteFactory.create(
        name="course-name", short_id="course-id", url_path="courses/public-course-url"
    )
    actor = UserFactory.create()
    drive_file = _drive_file(site)
    old_key = drive_file.s3_key
    new_key = f"{site.s3_path}/lecture.pdf"
    s3.put_object(Bucket=BUCKET, Key=old_key, Body=b"Lecture notes")
    other_content = WebsiteContentFactory.create(file=old_key)
    content = WebsiteContentFactory.create(
        website=site,
        type=CONTENT_TYPE_RESOURCE,
        file=old_key,
        updated_by=site.owner,
    )
    video = WebsiteContentFactory.create(
        website=site,
        type=CONTENT_TYPE_RESOURCE,
        metadata={
            "resourcetype": RESOURCE_TYPE_VIDEO,
            "video_files": {field: {"content": content.text_id, "website": site.name}},
        },
        is_page_content=True,
    )
    state = video.content_sync_state
    state.synced_checksum = state.current_checksum
    state.save(update_fields=["synced_checksum"])
    WebsiteContentFactory.create(website=site, title="Unrelated pending edit")
    config = SiteConfig(site.starter.config)
    assert f"/{old_key}" in serialize_content_to_file(config, video)

    _run_move(user=actor.email)

    drive_file.refresh_from_db()
    content.refresh_from_db()
    other_content.refresh_from_db()
    video.refresh_from_db()
    state.refresh_from_db()
    assert drive_file.s3_key == content.file.name == new_key
    assert other_content.file.name == old_key
    keys = {row["Key"] for row in s3.list_objects_v2(Bucket=BUCKET)["Contents"]}
    assert keys == {old_key, new_key}
    assert content.updated_by_id == site.owner_id
    assert not state.is_synced
    assert f"/{site.url_path}/lecture.pdf" in serialize_content_to_file(config, video)
    sync_task.assert_called_once_with(
        site.name, commit_user_id=actor.pk, content_ids=[content.pk, video.pk]
    )
    sync_task.return_value.get.assert_not_called()


@pytest.mark.parametrize("failure", ["copy", "delete"])
def test_syncs_successful_moves_after_an_s3_failure(s3, sync_task, mocker, failure):
    """Queue the site that saved content when the other site's move failed."""
    actor = UserFactory.create()
    moved = _drive_file(WebsiteFactory.create())
    failed = _drive_file(WebsiteFactory.create())
    source_key, failed_key = moved.s3_key, failed.s3_key
    content = WebsiteContentFactory.create(website=moved.website, file=source_key)
    failed_content = WebsiteContentFactory.create(
        website=failed.website, file=failed_key
    )
    s3.put_object(Bucket=BUCKET, Key=source_key, Body=b"Move this")
    if failure == "delete":
        s3.put_object(Bucket=BUCKET, Key=failed_key, Body=b"Retain this")
        delete_object = s3.delete_object

        def delete_other_objects(*, Bucket, Key):
            if Key == failed_key:
                raise ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject")
            return delete_object(Bucket=Bucket, Key=Key)

        mocker.patch.object(s3, "delete_object", side_effect=delete_other_objects)
    stderr = StringIO()

    _run_move(user=actor.email, stderr=stderr)

    moved.refresh_from_db()
    content.refresh_from_db()
    failed.refresh_from_db()
    failed_content.refresh_from_db()
    assert moved.s3_key == content.file.name == f"{moved.website.s3_path}/lecture.pdf"
    assert failed.s3_key == failed_content.file.name == failed_key
    assert failed_key in stderr.getvalue()
    keys = {row["Key"] for row in s3.list_objects_v2(Bucket=BUCKET)["Contents"]}
    assert moved.s3_key in keys
    assert source_key not in keys
    assert (failed_key in keys) == (failure == "delete")
    sync_task.assert_called_once_with(
        moved.website.name, commit_user_id=actor.pk, content_ids=[content.pk]
    )
    sync_task.return_value.get.assert_not_called()


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_syncs_completed_moves_when_interrupted(s3, sync_task, mocker, error):
    """Queue both the completed site and the saved moves from the current site."""
    actor = UserFactory.create()
    sites = WebsiteFactory.create_batch(2)
    resources = {}
    for site in sites:
        for filename in ("first.pdf", "second.pdf"):
            drive_file = _drive_file(site, filename)
            key = drive_file.s3_key
            resources[key] = WebsiteContentFactory.create(website=site, file=key)
            s3.put_object(Bucket=BUCKET, Key=key, Body=b"Lecture notes")
    copy = mocker.patch.object(
        s3,
        "copy_object",
        wraps=s3.copy_object,
        side_effect=[DEFAULT, DEFAULT, DEFAULT, error],
    )

    with pytest.raises(error):
        _run_move(user=actor.email)

    copied_keys = {
        call.kwargs["CopySource"].split("/", 1)[1] for call in copy.call_args_list[:3]
    }
    assert len(copied_keys) == 3
    for key, resource in resources.items():
        resource.refresh_from_db()
        assert (resource.file.name != key) == (key in copied_keys)
    assert sync_task.call_count == len(sites)
    sync_task.assert_has_calls(
        [
            mocker.call(
                site.name,
                commit_user_id=actor.pk,
                content_ids=sorted(
                    resources[key].pk
                    for key in copied_keys
                    if resources[key].website_id == site.pk
                ),
            )
            for site in sites
        ],
        any_order=True,
    )


def test_invalid_s3_prefix_does_not_abort_other_repairs(s3, sync_task):
    """Log a malformed source path and continue to queue successful repairs."""
    actor = UserFactory.create()
    invalid_site = WebsiteFactory.create()
    invalid_file = _drive_file(invalid_site)
    invalid_key = invalid_file.s3_key
    invalid_site.starter.config.pop("root-url-path")
    invalid_site.starter.save(update_fields=["config"])
    moved = _drive_file(WebsiteFactory.create())
    content = WebsiteContentFactory.create(website=moved.website, file=moved.s3_key)
    s3.put_object(Bucket=BUCKET, Key=moved.s3_key, Body=b"Lecture notes")
    stderr = StringIO()

    _run_move(user=actor.email, stderr=stderr)

    invalid_file.refresh_from_db()
    content.refresh_from_db()
    assert (
        f"Error moving {invalid_key}: site {invalid_site.name} has no S3 root path"
        in stderr.getvalue()
    )
    assert invalid_file.s3_key == invalid_key
    assert content.file.name == f"{moved.website.s3_path}/lecture.pdf"
    sync_task.assert_called_once_with(
        moved.website.name, commit_user_id=actor.pk, content_ids=[content.pk]
    )


def test_noop_does_not_queue_sync(s3, sync_task):
    """An already-correct path needs no repair or Git sync."""
    site = WebsiteFactory.create(name="course-id-course-name", short_id="course-id")
    key = f"{site.s3_path}/lecture.pdf"
    drive_file = DriveFileFactory.create(
        website=site, mime_type="application/pdf", s3_key=key
    )
    s3.put_object(Bucket=BUCKET, Key=key, Body=b"Already in place")

    _run_move(user=UserFactory.create().email)

    drive_file.refresh_from_db()
    assert drive_file.s3_key == key
    sync_task.assert_not_called()
    keys = [row["Key"] for row in s3.list_objects_v2(Bucket=BUCKET)["Contents"]]
    assert keys == [key]


def test_drive_file_move_without_site_content_does_not_queue_sync(s3, sync_task):
    """A matching file path in another site does not count as a saved repair."""
    drive_file = _drive_file(WebsiteFactory.create())
    old_key = drive_file.s3_key
    foreign = WebsiteContentFactory.create(file=f"/{old_key}")
    s3.put_object(Bucket=BUCKET, Key=old_key, Body=b"Move this")

    _run_move(user=UserFactory.create().email)

    drive_file.refresh_from_db()
    foreign.refresh_from_db()
    assert drive_file.s3_key == f"{drive_file.website.s3_path}/lecture.pdf"
    assert foreign.file.name == f"/{old_key}"
    keys = {row["Key"] for row in s3.list_objects_v2(Bucket=BUCKET)["Contents"]}
    assert keys == {old_key, drive_file.s3_key}
    sync_task.assert_not_called()


@pytest.mark.parametrize(
    "email",
    [None, "", "unknown@example.com", "inactive@example.com"],
    ids=["missing", "blank", "unknown", "inactive"],
)
def test_invalid_user_fails_before_s3_moves(sync_task, mocker, email):
    """Reject invalid attribution before a copy, delete, or database write."""
    UserFactory.create(email="inactive@example.com", is_active=False)
    drive_file = _drive_file(WebsiteFactory.create())
    old_key = drive_file.s3_key
    content = WebsiteContentFactory.create(website=drive_file.website, file=old_key)
    get_client = mocker.patch(
        "gdrive_sync.management.commands.move_misplaced_s3_keys.get_boto3_client"
    )
    user_option = {"user": email} if email is not None else {}

    with pytest.raises(CommandError, match=r"--user must be.*active Studio user"):
        call_command("move_misplaced_s3_keys", **user_option)

    drive_file.refresh_from_db()
    content.refresh_from_db()
    assert drive_file.s3_key == content.file.name == old_key
    get_client.assert_not_called()
    sync_task.assert_not_called()


def test_moves_without_user_when_backend_is_disabled(s3, sync_task, settings):
    """S3 and Studio can be repaired with Git sync disabled."""
    settings.CONTENT_SYNC_BACKEND = ""
    drive_file = _drive_file(WebsiteFactory.create())
    content = WebsiteContentFactory.create(
        website=drive_file.website,
        file=drive_file.s3_key,
        updated_by=drive_file.website.owner,
    )
    s3.put_object(Bucket=BUCKET, Key=drive_file.s3_key, Body=b"Move this")

    _run_move()

    drive_file.refresh_from_db()
    content.refresh_from_db()
    assert (
        drive_file.s3_key
        == content.file.name
        == f"{drive_file.website.s3_path}/lecture.pdf"
    )
    assert content.updated_by_id == drive_file.website.owner_id
    sync_task.assert_not_called()
