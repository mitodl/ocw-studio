"""
Tests for the backfill_gdrive_folder management command.

Tests that the backfill is performed and DriveFile is properly created.
"""

from io import StringIO
from unittest.mock import ANY

import pytest
from botocore.exceptions import EndpointConnectionError
from django.core.management import call_command

from gdrive_sync.constants import DRIVE_MIMETYPE_FOLDER
from gdrive_sync.models import DriveFile
from websites.factories import WebsiteContentFactory, WebsiteFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def mock_get_drive_service(mocker):
    """Mock Google Drive service"""
    mock_gdrive_service = mocker.Mock()

    mock_gdrive_service.files().create().execute.return_value = {"id": "test_id"}

    mock_gdrive_service.files().get().execute.return_value = {
        "id": "test_id",
        "md5Checksum": "test_checksum",
        "webContentLink": "test_link",
    }

    mock_gdrive_service.files().list().execute.return_value = {
        "files": [{"id": "test_id", "mimeType": "text/plain"}],
        "nextPageToken": None,
    }
    return mocker.patch(
        "gdrive_sync.api.get_drive_service", return_value=mock_gdrive_service
    )


@pytest.fixture
def resource(mocker, mock_get_drive_service, storage):
    """Create a resource whose website's Drive folder lacks its file"""
    mocker.patch(
        "gdrive_sync.api.query_files",
        return_value=[{"id": "test_folder", "mimeType": DRIVE_MIMETYPE_FOLDER}],
    )
    mocker.patch(
        "gdrive_sync.management.commands.backfill_gdrive_folder.walk_gdrive_folder",
        return_value=[{"id": "test_file"}],
    )
    # The command binds this name when first imported, which other tests can do
    mocker.patch(
        "gdrive_sync.management.commands.backfill_gdrive_folder.get_drive_service",
        mock_get_drive_service,
    )
    # The command reads the settings module, which the settings fixture leaves alone
    mocker.patch("main.settings.AWS_STORAGE_BUCKET_NAME", storage.name)
    website = WebsiteFactory.create(
        name="Test Site", short_id="test-site", gdrive_folder="test_folder"
    )
    return WebsiteContentFactory.create(
        website=website,
        title="test.txt",
        type="resource",
        file="/test_path/test_file",
        metadata={
            "file_type": "text/plain",
            "title": "test.txt",
            "resourcetype": "Document",
        },
    )


def test_backfill_gdrive_folder(mock_get_drive_service, storage, resource):
    """The file should be read from S3, sent to Drive, and get a DriveFile"""
    storage.put("test_path/test_file", b"from s3")
    create = mock_get_drive_service.return_value.files().create
    create.reset_mock()

    call_command("backfill_gdrive_folder", filter="test-site")

    create.assert_called_once_with(
        body=ANY, media_body=ANY, fields="id", supportsAllDrives=True
    )
    media = create.call_args.kwargs["media_body"]
    assert media.getbytes(0, media.size()) == b"from s3"
    drive_file = DriveFile.objects.get(file_id="test_id")
    assert drive_file.checksum == "test_checksum"
    assert drive_file.name == "test.txt"
    assert drive_file.mime_type == "text/plain"
    assert drive_file.resource == resource


@pytest.mark.parametrize("error", [None, EndpointConnectionError(endpoint_url="s3")])
def test_a_failed_download_is_skipped(
    mock_get_drive_service, resource, s3_requests, error
):
    """A missing file or a lost connection is reported, with nothing sent to Drive"""

    def fail(_):
        if error:
            raise error

    s3_requests.on("HeadObject", fail)
    create = mock_get_drive_service.return_value.files().create
    create.reset_mock()
    stdout = StringIO()

    call_command("backfill_gdrive_folder", filter="test-site", stdout=stdout)

    assert "Error downloading /test_path/test_file" in stdout.getvalue()
    create.assert_not_called()
    assert not DriveFile.objects.exists()
