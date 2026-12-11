"""Tests for the sync_gdrive_files management command."""

from http import HTTPStatus

import pytest
from django.core.management import CommandError, call_command
from django.test import TestCase

from content_sync.api import get_sync_backend, publish_website
from content_sync.backends.github import GithubBackend
from content_sync.constants import VERSION_DRAFT
from content_sync.models import ContentSyncState
from gdrive_sync.constants import DRIVE_FOLDER_VIDEOS_FINAL, DriveFileStatus
from gdrive_sync.factories import DriveFileFactory
from gdrive_sync.management.commands import sync_gdrive_files
from gdrive_sync.models import DriveFile
from users.factories import UserFactory
from websites.api import auto_link_video_captions_transcript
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


def _sync_selected(drive_file):
    site = drive_file.website
    _sync_files(filter=site.name, filename=drive_file.name, user=site.owner.email)


def _sync_to_git(content):
    get_sync_backend(content.website).sync_all_content_to_backend(
        query_set=content.website.websitecontent_set.filter(pk=content.pk)
    )


def _track(website, name):
    return WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        is_page_content=True,
        dirpath="content/resources",
        filename=name.replace(".", "_"),
        file=f"{website.s3_path}/{name}",
    )


@pytest.fixture
def drive_listing(mocker):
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
    mocker.patch.object(sync_gdrive_files, "transcode_gdrive_video")

    def list_file(website, name, mime_type, **fields):
        drive_file = DriveFileFactory.create(
            website=website,
            name=name,
            mime_type=mime_type,
            s3_key=f"{website.s3_path}/{name}",
            **fields,
        )
        drive_listing.return_value = (
            {"files": [{"id": drive_file.pk, "name": name}]},
            [],
        )
        mocker.patch("gdrive_sync.api.get_s3_content_type", return_value=mime_type)
        return drive_file

    return list_file


@pytest.fixture
def imported_video(list_drive_file, git_commit):
    selected = list_drive_file(
        WebsiteFactory.create(),
        "lecture.mp4",
        "video/mp4",
        drive_path=DRIVE_FOLDER_VIDEOS_FINAL,
    )
    _sync_selected(selected)
    selected.refresh_from_db()
    return selected


@pytest.fixture
def git_commit(mocker, settings):
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    settings.CONTENT_SYNC_RETRIES = 1
    mocker.patch("content_sync.apis.github.get_token")
    mocker.patch("content_sync.apis.github.Github")
    return mocker.patch("content_sync.apis.github.GithubApiWrapper.commit_tree")


def _git_files(elements):
    return {
        element._identity["path"]: element._identity["content"]  # noqa: SLF001
        for element in elements
    }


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


@pytest.mark.parametrize(
    "file_info",
    [("notes.pdf", "application/pdf"), ("lecture_captions.vtt", "text/vtt")],
)
def test_failed_import_leaves_edit_pending(
    imported_video, list_drive_file, git_commit, mocker, file_info
):
    """An import failure before or after saving the resource leaves its draft pending."""
    website = imported_video.website
    name, mime_type = file_info
    resource = _track(website, name)
    selected = list_drive_file(website, name, mime_type, resource=resource)
    _sync_to_git(resource)
    resource.title = "Pending title"
    resource.updated_by = UserFactory.create()
    resource.save(update_fields=["title", "updated_by"])
    if mime_type == "application/pdf":
        reader = mocker.patch("gdrive_sync.api.GDriveStreamReader")
        reader.return_value.read.return_value = b"invalid PDF"
    else:
        mocker.patch(
            "gdrive_sync.api.sync_website_content_references",
            side_effect=ValueError("Invalid link"),
        )
    git_commit.reset_mock()

    _sync_selected(selected)

    selected.refresh_from_db()
    assert selected.status == DriveFileStatus.FAILED
    assert selected.sync_error
    assert selected.resource.metadata == resource.metadata
    git_commit.assert_not_called()
    assert not selected.resource.content_sync_state.is_synced


def test_failed_import_preserves_newer_status(list_drive_file, mocker):
    stale = list_drive_file(WebsiteFactory.create(), "notes.pdf", "application/pdf")
    current = DriveFile.objects.get(pk=stale.pk)
    current.update_status(DriveFileStatus.UPLOAD_COMPLETE)
    mocker.patch.object(DriveFile.objects, "get", return_value=stale)
    mocker.patch("gdrive_sync.api.get_pdf_title", side_effect=ValueError("Invalid PDF"))

    _sync_selected(stale)

    stale.refresh_from_db()
    assert stale.status == DriveFileStatus.UPLOAD_COMPLETE
    assert stale.updated_on == current.updated_on


@pytest.mark.parametrize(
    ("success", "result"), [(False, OSError("Upload failed")), (True, None)]
)
def test_failed_upload_skips_import(list_drive_file, mocker, success, result):
    """An upload must return the Drive file ID before the command imports it."""
    selected = list_drive_file(WebsiteFactory.create(), "notes.txt", "text/plain")
    upload = sync_gdrive_files.process_drive_file.apply.return_value
    upload.successful.return_value = success
    upload.result = result
    import_resource = mocker.patch.object(sync_gdrive_files, "_import_resource")

    _sync_selected(selected)

    import_resource.assert_not_called()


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

    _sync_selected(caption)

    git_commit.assert_called_once()
    elements, author = git_commit.call_args.args
    files = _git_files(elements)
    assert "file_size: 2048\n" in files["content/resources/lecture_mp4.md"]
    assert author == website.owner


@pytest.mark.parametrize("selected_file", ["video", "caption"])
def test_publish_recovers_related_file_after_failed_sync(
    imported_video, list_drive_file, git_commit, mocker, selected_file
):
    video = imported_video.resource
    website = video.website
    caption = _track(website, "lecture_captions.vtt")
    if selected_file == "video":
        selected, pending = imported_video, caption
    else:
        selected = list_drive_file(
            website, "lecture_captions.vtt", "text/vtt", resource=caption
        )
        pending = video
    editor = UserFactory.create()
    pending.title = "Another editor's pending title"
    pending.updated_by = editor
    pending.save(update_fields=["title", "updated_by"])

    git_commit.side_effect = RuntimeError("Git unavailable")
    with pytest.raises(RuntimeError, match="Git unavailable"):
        _sync_selected(selected)
    assert caption in video.referenced_by.all()

    git_commit.side_effect = None
    git_commit.reset_mock()
    _sync_selected(selected)

    git_commit.assert_called_once()
    elements, author = git_commit.call_args.args
    resource = selected.resource
    assert _git_files(elements).keys() == {f"{resource.dirpath}/{resource.filename}.md"}
    assert author == website.owner
    pending.refresh_from_db()
    assert not pending.content_sync_state.is_synced

    git_commit.reset_mock()
    mocker.patch.object(GithubBackend, "merge_backend_draft")
    mocker.patch("content_sync.api.tasks.update_mass_build_pipelines_on_publish.delay")
    publish_website(
        website.name, VERSION_DRAFT, prepublish=False, trigger_pipeline=False
    )

    git_commit.assert_called_once()
    elements, author = git_commit.call_args.args
    assert _git_files(elements).keys() == {f"{pending.dirpath}/{pending.filename}.md"}
    assert author == editor
    pending.refresh_from_db()
    assert pending.content_sync_state.is_synced


@pytest.mark.parametrize(
    ("existing_name", "new_name"),
    [
        ("lecture_captions-es.vtt", "lecture_captions.vtt"),
        ("lecture_transcript-es.pdf", "lecture_transcript.pdf"),
    ],
)
def test_video_sync_includes_only_newly_linked_tracks(
    imported_video, git_commit, existing_name, new_name
):
    video = imported_video.resource
    website = video.website
    existing = _track(website, existing_name)
    assert auto_link_video_captions_transcript(video)
    new = _track(website, new_name)
    video_path = f"{video.dirpath}/{video.filename}.md"
    expected_paths = {video_path, f"{new.dirpath}/{new.filename}.md"}
    git_commit.reset_mock()

    _sync_selected(imported_video)

    git_commit.assert_called_once()
    elements, author = git_commit.call_args.args
    files = _git_files(elements)
    assert files.keys() == expected_paths
    assert new_name in files[video_path]
    assert existing_name in files[video_path]
    assert author == website.owner
    _sync_selected(imported_video)
    git_commit.assert_called_once()
    existing.refresh_from_db()
    assert existing.content_sync_state.synced_checksum is None


def test_video_relink_syncs_track_missing_from_git(imported_video, git_commit):
    """The video can already name the caption in Git while its Markdown is missing."""
    video = imported_video.resource
    track = _track(video.website, "lecture_captions.vtt")
    auto_link_video_captions_transcript(video)
    _sync_to_git(video)
    del video.metadata["video_files"]["video_captions_resources"]
    video.save(update_fields=["metadata"])
    git_commit.reset_mock()

    _sync_selected(imported_video)

    git_commit.assert_called_once()
    assert _git_files(git_commit.call_args.args[0]).keys() == {
        f"{track.dirpath}/{track.filename}.md"
    }
    track.title = "Pending caption edit"
    track.save(update_fields=["title"])
    ContentSyncState.objects.filter(content=track).update(synced_checksum=None)
    video.refresh_from_db()
    del video.metadata["video_files"]["video_captions_resources"]
    video.save(update_fields=["metadata"])
    _sync_selected(imported_video)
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
