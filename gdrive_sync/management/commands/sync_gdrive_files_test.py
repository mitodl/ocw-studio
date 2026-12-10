"""Tests for the sync_gdrive_files management command."""

import pytest
from django.core.management import CommandError, call_command

from gdrive_sync.factories import DriveFileFactory
from gdrive_sync.management.commands import sync_gdrive_files
from users.factories import UserFactory
from websites.constants import CONTENT_TYPE_RESOURCE
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    create_video_resource,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def drive_listing(mocker):
    """Mock the Drive file listing."""
    return mocker.patch.object(sync_gdrive_files, "_get_gdrive_files")


@pytest.fixture
def mock_backend(mocker):
    """Capture the command's synchronous backend call."""
    return mocker.patch.object(sync_gdrive_files, "get_sync_backend")


@pytest.mark.parametrize("actor", ["missing", "unknown", "inactive"])
def test_validates_user_before_processing(drive_listing, mock_backend, actor):
    """Reject an invalid operator before querying Drive or accessing Git."""
    website = WebsiteFactory.create()
    options = {"filter": website.name}
    if actor == "unknown":
        options["user"] = "unknown@example.com"
    elif actor == "inactive":
        options["user"] = UserFactory.create(is_active=False).email

    with pytest.raises(CommandError, match="--user"):
        call_command("sync_gdrive_files", **options)

    drive_listing.assert_not_called()
    mock_backend.assert_not_called()


def test_attributes_sync_of_selected_files_and_linked_video(
    drive_listing, mock_backend, mocker, django_capture_on_commit_callbacks
):
    """Sync the reprocessed resources and updated video using the operator."""
    website = WebsiteFactory.create()
    WebsiteFactory.create()
    operator = UserFactory.create()
    video = create_video_resource(website, "lecture_mp4")
    WebsiteContentFactory.create(website=website)

    caption_resource = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        file=f"{website.s3_path}/lecture_captions.vtt",
        metadata={"file_size": 10},
        owner=website.owner,
        updated_by=website.owner,
    )
    caption = DriveFileFactory.create(
        website=website,
        resource=caption_resource,
        name="lecture_captions.vtt",
        mime_type="text/vtt",
        size=10,
        s3_key=caption_resource.file.name,
    )
    notes = DriveFileFactory.create(
        website=website,
        name="notes.txt",
        mime_type="text/plain",
        s3_key=f"{website.s3_path}/notes.txt",
    )
    selected = [{"id": f.file_id, "name": f.name} for f in (caption, notes)]
    drive_listing.return_value = (
        {"files": [*selected, {"id": "skipped", "name": "skipped.txt"}]},
        [],
    )
    process = mocker.patch.object(sync_gdrive_files, "process_file_result")
    upload = mocker.patch.object(sync_gdrive_files.process_drive_file, "apply")
    mocker.patch("gdrive_sync.api.get_s3_content_type", return_value="text/plain")

    create_resource = sync_gdrive_files.create_gdrive_resource_content

    def import_with_callbacks(*args, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            create_resource(*args, **kwargs)

    mocker.patch.object(
        sync_gdrive_files,
        "create_gdrive_resource_content",
        side_effect=import_with_callbacks,
    )

    call_command(
        "sync_gdrive_files",
        filter=website.short_id,
        filename=f"{caption.name}, {notes.name}",
        user=operator.email,
    )

    drive_listing.assert_called_once_with(website)
    assert process.call_args_list == [mocker.call(file, website) for file in selected]
    assert upload.call_args_list == [mocker.call((file["id"],)) for file in selected]
    caption_resource.refresh_from_db()
    notes.refresh_from_db()
    assert caption_resource.owner == caption_resource.updated_by == website.owner
    assert notes.resource.owner is None
    assert notes.resource.updated_by is None
    assert caption_resource in video.referenced_by.all()

    mock_backend.assert_called_once_with(website)
    sync = mock_backend.return_value.sync_all_content_to_backend
    sync.assert_called_once()
    assert sync.call_args.kwargs["commit_user"] == operator
    assert set(sync.call_args.kwargs["query_set"].values_list("pk", flat=True)) == {
        caption_resource.pk,
        notes.resource_id,
        video.pk,
    }


def test_no_matching_filename_skips_sync(drive_listing, mock_backend, mocker):
    """Leave pending edits alone when the filename selects no Drive files."""
    website = WebsiteFactory.create()
    operator = UserFactory.create()
    WebsiteContentFactory.create(website=website)
    drive_listing.return_value = ({"files": [{"id": "notes", "name": "notes.txt"}]}, [])
    process = mocker.patch.object(sync_gdrive_files, "process_file_result")

    call_command(
        "sync_gdrive_files",
        filter=website.name,
        filename="missing.txt",
        user=operator.email,
    )

    drive_listing.assert_called_once_with(website)
    process.assert_not_called()
    mock_backend.assert_not_called()
