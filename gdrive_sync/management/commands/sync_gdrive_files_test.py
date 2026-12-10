"""Tests for the sync_gdrive_files management command."""

from http import HTTPStatus

import pytest
from django.core.management import CommandError, call_command
from django.test import TestCase

from gdrive_sync.factories import DriveFileFactory
from gdrive_sync.management.commands import sync_gdrive_files
from users.factories import UserFactory
from websites.constants import CONTENT_TYPE_RESOURCE, RESOURCE_TYPE_VIDEO
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    create_video_resource,
)

pytestmark = pytest.mark.django_db


def _sync_files(**options):
    with TestCase.captureOnCommitCallbacks(execute=True):
        call_command("sync_gdrive_files", **options)


@pytest.fixture
def drive_listing(mocker):
    """Mock the Drive file listing."""
    return mocker.patch.object(sync_gdrive_files, "_get_gdrive_files")


@pytest.fixture
def mock_backend(mocker):
    """Capture the command's synchronous backend call."""
    return mocker.patch.object(sync_gdrive_files, "get_sync_backend")


@pytest.fixture
def list_drive_file(drive_listing, mocker):
    """List an uploaded file and let Studio import and link the real resource."""
    mocker.patch.object(sync_gdrive_files, "process_file_result")
    mocker.patch.object(sync_gdrive_files.process_drive_file, "apply")

    def list_file(website, name, mime_type):
        drive_file = DriveFileFactory.create(
            website=website,
            name=name,
            mime_type=mime_type,
            s3_key=f"{website.s3_path}/{name}",
        )
        drive_listing.return_value = (
            {"files": [{"id": drive_file.pk, "name": name}]},
            [],
        )
        mocker.patch("gdrive_sync.api.get_s3_content_type", return_value=mime_type)
        return drive_file

    return list_file


@pytest.fixture
def git_commit(mocker, settings):
    """Capture the serialized files that the GitHub backend would commit."""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    mocker.patch("content_sync.apis.github.get_token")
    mocker.patch("content_sync.apis.github.Github")
    return mocker.patch("content_sync.apis.github.GithubApiWrapper.commit_tree")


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
    drive_listing, mock_backend, mocker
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

    _sync_files(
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


def test_commits_deferred_video_file_size(list_drive_file, git_commit, mocker):
    """Attaching a caption commits the size fetched from the video's archive."""
    website = WebsiteFactory.create()
    caption = list_drive_file(website, "lecture_captions.vtt", "text/vtt")
    video = WebsiteContentFactory.build(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        is_page_content=True,
        dirpath="content/resources",
        filename="lecture_mp4",
        metadata={
            "resourcetype": RESOURCE_TYPE_VIDEO,
            "video_metadata": {"source": "youtube", "youtube_id": "lecture"},
            "video_files": {"archive_url": "https://example.org/lecture.mp4"},
            "file_size": 1,
        },
    )
    video.skip_sync = True
    video.save()
    mocker.patch(
        "videos.threeplay_sync.threeplay_transcript_api_request",
        return_value={"data": []},
    )
    mocker.patch(
        "videos.tasks.requests.head",
        return_value=mocker.Mock(
            status_code=HTTPStatus.OK, headers={"Content-Length": "2048"}
        ),
    )

    _sync_files(filter=website.name, filename=caption.name, user=website.owner.email)

    git_commit.assert_called_once()
    elements, author = git_commit.call_args.args
    files = {
        element._identity["path"]: element._identity["content"]  # noqa: SLF001
        for element in elements
    }
    assert "file_size: 2048\n" in files["content/resources/lecture_mp4.md"]
    assert author == website.owner


@pytest.mark.parametrize(
    ("name", "mime_type"),
    [
        ("lecture_captions.vtt", "text/vtt"),
        ("lecture_transcript.pdf", "application/pdf"),
    ],
)
def test_retry_syncs_already_linked_video(list_drive_file, git_commit, name, mime_type):
    """A retry publishes the pending link and leaves unrelated edits pending."""
    website = WebsiteFactory.create()
    selected = list_drive_file(website, name, mime_type)
    video = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        is_page_content=True,
        filename="lecture_mp4",
        metadata={"resourcetype": RESOURCE_TYPE_VIDEO},
    )
    video_state = video.content_sync_state
    video_state.synced_checksum = video_state.current_checksum
    video_state.save(update_fields=["synced_checksum"])
    unrelated = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        is_page_content=True,
        metadata={"resourcetype": RESOURCE_TYPE_VIDEO},
    )
    options = {"filter": website.name, "filename": name, "user": website.owner.email}
    git_commit.side_effect = RuntimeError("Git unavailable")
    with pytest.raises(RuntimeError, match="Git unavailable"):
        _sync_files(**options)
    selected.refresh_from_db()
    assert selected.resource in video.referenced_by.all()
    video_state.refresh_from_db()
    assert not video_state.is_synced

    git_commit.side_effect = None
    git_commit.reset_mock()
    _sync_files(**options)

    git_commit.assert_called_once()
    video_state.refresh_from_db()
    selected.resource.refresh_from_db()
    unrelated.refresh_from_db()
    assert video_state.is_synced
    assert selected.resource.content_sync_state.is_synced
    assert not unrelated.content_sync_state.is_synced

    _sync_files(**options)
    git_commit.assert_called_once()


def test_no_matching_filename_skips_sync(drive_listing, mock_backend, mocker):
    """Leave pending edits alone when the filename selects no Drive files."""
    website = WebsiteFactory.create()
    operator = UserFactory.create()
    WebsiteContentFactory.create(website=website)
    drive_listing.return_value = ({"files": [{"id": "notes", "name": "notes.txt"}]}, [])
    process = mocker.patch.object(sync_gdrive_files, "process_file_result")

    _sync_files(
        filter=website.name,
        filename="missing.txt",
        user=operator.email,
    )

    drive_listing.assert_called_once_with(website)
    process.assert_not_called()
    mock_backend.assert_not_called()
