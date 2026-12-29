"""gdrive_sync.api tests"""

import json
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db import DatabaseError
from googleapiclient.http import MediaDownloadProgress
from mitol.common.utils import now_in_utc
from moto import mock_aws

from gdrive_sync import api
from gdrive_sync.api import (
    GDriveStreamReader,
    _link_resource_to_video,
    _link_video_caption_transcript_resources,
    create_gdrive_resource_content,
    gdrive_root_url,
    get_resource_type,
    process_file_result,
    rename_file,
    transcode_gdrive_video,
    unlinked_caption_warnings,
    update_sync_status,
    walk_gdrive_folder,
)
from gdrive_sync.conftest import (
    LIST_VIDEO_RESPONSES,
    all_starters_items_fields,
    generate_related_content_data,
    setup_s3_test_file_bucket,
)
from gdrive_sync.constants import (
    DRIVE_FILE_FIELDS,
    DRIVE_FOLDER_FILES_FINAL,
    DRIVE_FOLDER_VIDEOS_FINAL,
    DRIVE_MIMETYPE_FOLDER,
    DriveFileStatus,
    WebsiteSyncStatus,
)
from gdrive_sync.factories import DriveFileFactory
from gdrive_sync.models import DriveFile
from users.factories import UserFactory
from videos.constants import VideoJobStatus, VideoStatus
from videos.factories import VideoFactory, VideoJobFactory
from websites.api import sync_website_content_references
from websites.constants import (
    CONTENT_FILENAMES_FORBIDDEN,
    CONTENT_TYPE_PAGE,
    CONTENT_TYPE_RESOURCE,
    RESOURCE_TYPE_DOCUMENT,
    RESOURCE_TYPE_IMAGE,
    RESOURCE_TYPE_OTHER,
    RESOURCE_TYPE_VIDEO,
)
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
    create_video_resource,
    site_config_with_resource_languages,
)
from websites.models import WebsiteContent
from websites.site_config_api import SiteConfig

pytestmark = pytest.mark.django_db
# pylint:disable=redefined-outer-name, too-many-arguments, unused-argument, protected-access


@pytest.fixture
def mock_service(mocker):
    """Mock google drive service"""
    return mocker.patch("gdrive_sync.api.get_drive_service")


@pytest.fixture
def mock_get_s3_content_type(mocker):
    """Mock gdrive_sync.api.get_s3_content_type"""
    mocker.patch(
        "gdrive_sync.api.get_s3_content_type", return_value="application/ms-word"
    )


def test_get_drive_service(settings, mocker):
    """get_drive_service should return a functional google resource"""
    settings.DRIVE_SERVICE_ACCOUNT_CREDS = '{"credentials": "data"}'
    mock_credentials = mocker.patch("gdrive_sync.api.ServiceAccountCredentials")
    service = api.get_drive_service()
    mock_credentials.from_service_account_info.assert_called_once_with(
        json.loads(settings.DRIVE_SERVICE_ACCOUNT_CREDS),
        scopes=["https://www.googleapis.com/auth/drive"],
    )
    assert service.files() is not None


@pytest.mark.parametrize("drive_id", [None, "testDrive"])
def test_query_files(settings, mock_service, drive_id):
    """query_files should return expected results"""
    settings.DRIVE_SHARED_ID = drive_id
    query = "(mimeType contains 'video/')"

    mock_list = mock_service.return_value.files.return_value.list
    mock_execute = mock_list.return_value.execute
    mock_execute.side_effect = LIST_VIDEO_RESPONSES

    drive_kwargs = {"driveId": drive_id, "corpora": "drive"} if drive_id else {}
    query_kwargs = {"q": query} if query else {}
    extra_kwargs = {**drive_kwargs, **query_kwargs}
    files = api.query_files(query=query, fields=DRIVE_FILE_FIELDS)
    assert (
        list(files)
        == LIST_VIDEO_RESPONSES[0]["files"] + LIST_VIDEO_RESPONSES[1]["files"]
    )
    assert mock_execute.call_count == 2
    expected_kwargs = {
        "supportsAllDrives": True,
        "includeItemsFromAllDrives": True,
        "fields": DRIVE_FILE_FIELDS,
        **extra_kwargs,
    }
    mock_list.assert_any_call(**expected_kwargs)
    mock_list.assert_any_call(
        pageToken=LIST_VIDEO_RESPONSES[0]["nextPageToken"], **expected_kwargs
    )


def test_get_parent_tree(mock_service):
    """get_parent_tree should return expected dict values"""
    mock_execute = mock_service.return_value.files.return_value.get.return_value.execute
    mock_execute.side_effect = [
        {"id": "3N", "name": "final", "parents": ["2N"]},
        {"id": "2N", "name": "semifinal", "parents": ["1N"]},
        {"id": "1N", "name": "drive", "parents": []},
    ]
    assert api.get_parent_tree(["3N"]) == [
        {"id": "2N", "name": "semifinal"},
        {"id": "3N", "name": "final"},
    ]


@pytest.fixture
def drive_download(mocker):
    """Stand in for the file's download from Google Drive"""
    return mocker.patch(
        "gdrive_sync.api.GDriveStreamReader",
        side_effect=lambda _: BytesIO(b"from drive"),
    )


@pytest.mark.parametrize("is_video", [True, False])
@pytest.mark.parametrize("current_s3_key", [None, "courses/website/current-file.png"])
def test_stream_to_s3(settings, storage, drive_download, is_video, current_s3_key):
    """stream_to_s3 should store the Drive file publicly, with its type"""
    drive_file = DriveFileFactory.create(
        name="A (Test) File!.ext",
        s3_key=current_s3_key,
        mime_type="video/mp4" if is_video else "application/pdf",
        drive_path=f"website/{DRIVE_FOLDER_VIDEOS_FINAL if is_video else DRIVE_FOLDER_FILES_FINAL}",
        status=DriveFileStatus.CREATED,
    )
    api.stream_to_s3(drive_file)
    if current_s3_key:
        expected_key = current_s3_key
    elif is_video:
        expected_key = f"{settings.DRIVE_S3_UPLOAD_PREFIX}/{drive_file.website.name}/{drive_file.file_id}/a-test-file.ext"
    else:
        expected_key = (
            f"{drive_file.s3_prefix}/{drive_file.website.name}/a-test-file.ext"
        )

    assert storage.contents() == {expected_key: b"from drive"}
    headers = storage.head(expected_key)
    assert headers["ContentType"] == drive_file.mime_type
    assert headers.get("ContentDisposition") == ("attachment" if is_video else None)
    assert storage.is_public(expected_key)
    drive_download.assert_called_once_with(drive_file)
    drive_file.refresh_from_db()
    assert drive_file.status == DriveFileStatus.UPLOAD_COMPLETE
    assert drive_file.s3_key == expected_key


def test_stream_to_s3_transfer_settings(storage, drive_download, mocker):
    """Large files should go up in 64 MB parts, five at a time"""
    transfer_manager = mocker.spy(boto3.s3.inject, "create_transfer_manager")
    api.stream_to_s3(DriveFileFactory.create(status=DriveFileStatus.CREATED))
    config = transfer_manager.call_args.args[1]
    assert config.multipart_chunksize == 64 * 1024 * 1024
    assert config.max_request_concurrency == 5


@pytest.mark.parametrize("fail_at", ["client", "upload"])
def test_stream_to_s3_error_marks_failed(
    storage, s3_requests, drive_download, mocker, fail_at
):
    """Task should mark DriveFile status as UPLOAD_FAILED and raise if S3 upload errors occur."""
    if fail_at == "client":
        mocker.patch(
            "botocore.session.Session.create_client", side_effect=BotoCoreError()
        )
    else:
        s3_requests.refuse("PutObject")
    drive_file = DriveFileFactory.create(status=DriveFileStatus.CREATED)
    with pytest.raises((BotoCoreError, ClientError)):
        api.stream_to_s3(drive_file)

    drive_file.refresh_from_db()
    assert drive_file.status == DriveFileStatus.UPLOAD_FAILED


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("parent_folder", "parent_folder_in_ancestors"),
    [(None, False), ("correct_parent", False), ("correct_parent", True)],
)
@pytest.mark.parametrize("folder_exists", [True, False])
def test_create_gdrive_folders(  # pylint:disable=too-many-locals,too-many-arguments  # noqa: PLR0913, PLR0917
    settings,
    mocker,
    parent_folder,
    parent_folder_in_ancestors,
    folder_exists,
    mock_service,
):
    """Task should make expected drive api and S3 upload calls"""
    website_short_id = "short_id"
    site_folder_id = "SiteFolderID"

    settings.DRIVE_SHARED_ID = "test_drive"
    settings.DRIVE_UPLOADS_PARENT_FOLDER_ID = parent_folder

    empty_yield = iter([])
    if folder_exists:
        existing_list_response = [{"id": site_folder_id, "parents": ["first_parent"]}]
    else:
        existing_list_response = []

    mock_list_files = mocker.patch(
        "gdrive_sync.api.query_files",
        side_effect=[
            iter(existing_list_response),
            empty_yield,
            empty_yield,
            empty_yield,
        ],
    )

    if parent_folder_in_ancestors:
        get_parent_tree_response = [{"id": "correct_parent"}, {"id": "first_parent"}]
    else:
        get_parent_tree_response = [{"id": "first_parent"}]

    mock_get_parent_tree = mocker.patch(
        "gdrive_sync.api.get_parent_tree",
        return_value=get_parent_tree_response,
    )

    base_query = "mimeType = 'application/vnd.google-apps.folder' and not trashed and "
    expected_folder_query = f"{base_query}name = '{website_short_id}'"
    expected_fields = "nextPageToken, files(id, name, parents)"

    mock_create = mock_service.return_value.files.return_value.create
    mock_execute = mock_create.return_value.execute
    mock_execute.side_effect = [
        {"id": site_folder_id},
        {"id": "sub1"},
        {"id": "sub2"},
        {"id": "sub3"},
    ]

    api.create_gdrive_folders(website_short_id=website_short_id)

    mock_list_files.assert_any_call(query=expected_folder_query, fields=expected_fields)

    if folder_exists and parent_folder:
        mock_get_parent_tree.assert_called_once_with(["first_parent"])
    else:
        mock_get_parent_tree.assert_not_called()

    if not folder_exists or (parent_folder and not parent_folder_in_ancestors):
        expected_file_metadata = {
            "name": website_short_id,
            "mimeType": DRIVE_MIMETYPE_FOLDER,
        }

        if parent_folder:
            expected_file_metadata["parents"] = [parent_folder]
        else:
            expected_file_metadata["parents"] = ["test_drive"]

        mock_create.assert_any_call(
            supportsAllDrives=True, body=expected_file_metadata, fields="id"
        )

    for subfolder in [DRIVE_FOLDER_FILES_FINAL, DRIVE_FOLDER_VIDEOS_FINAL]:
        expected_folder_query = (
            f"{base_query}name = '{subfolder}' and parents = '{site_folder_id}'"
        )
        expected_file_metadata = {
            "name": subfolder,
            "mimeType": DRIVE_MIMETYPE_FOLDER,
            "parents": [site_folder_id],
        }
        mock_list_files.assert_any_call(
            query=expected_folder_query, fields=expected_fields
        )
        mock_create.assert_any_call(
            supportsAllDrives=True, body=expected_file_metadata, fields="id"
        )


@pytest.mark.parametrize(
    ("filename", "in_file_dir", "mimetype", "expected_type"),
    [
        [  # noqa: PT007
            "file.docx",
            True,
            "application/ms-word",
            RESOURCE_TYPE_DOCUMENT,
        ],
        ["file.html", True, "text/html", RESOURCE_TYPE_DOCUMENT],  # noqa: PT007
        ["file.mp4", True, "video/mp4", RESOURCE_TYPE_OTHER],  # noqa: PT007
        ["file.mp4", False, "video/mp4", RESOURCE_TYPE_VIDEO],  # noqa: PT007
        ["file.jpeg", True, "image/jpeg", RESOURCE_TYPE_IMAGE],  # noqa: PT007
        ["file.py", True, "application/python", RESOURCE_TYPE_OTHER],  # noqa: PT007
        ["file_captions-en-US.vtt", True, "text/vtt", RESOURCE_TYPE_OTHER],  # noqa: PT007
        ["file_captions-en-US.webvtt", True, "text/vtt", RESOURCE_TYPE_OTHER],  # noqa: PT007
    ],
)
def test_get_resource_type(
    storage, in_file_dir, filename, mimetype, expected_type
) -> str:
    """get_resource_type should return the expected value for an S3 object"""
    storage.put(filename, ContentType=mimetype)
    drive_file = DriveFileFactory.build(
        s3_key=filename,
        drive_path=(
            DRIVE_FOLDER_FILES_FINAL if in_file_dir else DRIVE_FOLDER_VIDEOS_FINAL
        ),
    )
    assert get_resource_type(drive_file) == expected_type


@pytest.mark.parametrize("is_video", [True, False])
@pytest.mark.parametrize("in_video_folder", [True, False])
@pytest.mark.parametrize("checksum", ["633410252", None])
@pytest.mark.parametrize("link", ["http://download/url", None])
def test_process_file_result(  # noqa: PLR0913, PLR0917
    settings, mocker, is_video, in_video_folder, checksum, link
):
    """process_file_result should create a DriveFile only if all conditions are met"""
    settings.DRIVE_SHARED_ID = "test_drive"
    settings.DRIVE_UPLOADS_PARENT_FOLDER_ID = "parent"
    website = WebsiteFactory.create()

    mocker.patch(
        "gdrive_sync.api.get_parent_tree",
        return_value=[
            {
                "id": "parent",
                "name": "ancestor_exists",
            },
            {
                "id": "websiteId",
                "name": website.short_id,
            },
            {
                "id": "subFolderId",
                "name": (
                    DRIVE_FOLDER_VIDEOS_FINAL
                    if in_video_folder
                    else DRIVE_FOLDER_FILES_FINAL
                ),
            },
        ],
    )

    file_result = {
        "id": "Ay5grfCTHr_12JCgxaoHrGve",
        "name": "test_file",
        "mimeType": "video/mp4" if is_video else "image/jpeg",
        "parents": ["subFolderId"],
        "webContentLink": link,
        "createdTime": "2021-07-28T00:06:40.439Z",
        "modifiedTime": "2021-07-29T14:25:19.375Z",
        "md5Checksum": checksum,
        "trashed": False,
    }
    correct_folder = is_video or (not is_video and not in_video_folder)
    process_file_result(file_result, website)
    drive_file = DriveFile.objects.filter(file_id=file_result["id"]).first()
    file_exists = drive_file is not None
    assert file_exists is (correct_folder and link is not None and checksum is not None)
    if drive_file:
        assert drive_file.checksum == checksum


@pytest.mark.parametrize("status", [DriveFileStatus.UPLOADING, DriveFileStatus.FAILED])
@pytest.mark.parametrize("same_checksum", [True, False])
@pytest.mark.parametrize("same_name", [True, False])
def test_process_file_result_update(settings, mocker, status, same_checksum, same_name):
    """
    An existing drive file should not be processed again if the checksum and name are the same, ond the status
    indicates that processing is complete or in progress.
    """
    settings.DRIVE_SHARED_ID = "test_drive"
    settings.DRIVE_UPLOADS_PARENT_FOLDER_ID = "parent"
    website = WebsiteFactory.create()
    mocker.patch(
        "gdrive_sync.api.get_parent_tree",
        return_value=[
            {
                "id": "parent",
                "name": "ancestor_exists",
            },
            {
                "id": "websiteId",
                "name": website.short_id,
            },
            {
                "id": "subFolderId",
                "name": DRIVE_FOLDER_FILES_FINAL,
            },
        ],
    )
    drive_file = DriveFileFactory.create(status=status, website=website)
    file_result = {
        "id": drive_file.file_id,
        "name": drive_file.name if same_name else "new-name",
        "mimeType": "image/jpeg",
        "parents": ["subFolderId"],
        "webContentLink": "http://link",
        "createdTime": "2021-07-28T00:06:40.439Z",
        "modifiedTime": "2021-07-29T14:25:19.375Z",
        "md5Checksum": drive_file.checksum if same_checksum else "new-check-sum",
        "trashed": False,
    }
    result = process_file_result(file_result, website)
    assert (result is None) is (
        same_name
        and same_checksum
        and status
        in (
            DriveFileStatus.UPLOADING,
            DriveFileStatus.UPLOAD_COMPLETE,
            DriveFileStatus.COMPLETE,
        )
    )


@pytest.mark.parametrize(
    ("replace_file", "other_owner"),
    [(True, None), (True, "resource"), (True, "drive_file"), (False, None)],
)
def test_process_file_result_replace_file(settings, mocker, replace_file, other_owner):
    """
    If replace_file is True, the file on the same path should be replaced with the new file.
    Otherwise, a new file should be created.
    """
    settings.DRIVE_SHARED_ID = "test_drive"
    settings.DRIVE_UPLOADS_PARENT_FOLDER_ID = "parent"
    delete = mocker.patch("gdrive_sync.signals.delete_s3_objects")
    website = WebsiteFactory.create()
    key = f"{website.s3_path}/file.jpg"
    resource = WebsiteContentFactory.create(
        website=website, type=CONTENT_TYPE_RESOURCE, file=key
    )
    if other_owner == "resource":
        WebsiteContentFactory.create(
            website=website, type=CONTENT_TYPE_RESOURCE, file=f"/{key}"
        )
    elif other_owner == "drive_file":
        DriveFileFactory.create(s3_key=key)
    parent_tree = [
        {
            "id": "parent",
            "name": "ancestor_exists",
        },
        {
            "id": "websiteId",
            "name": website.short_id,
        },
        {
            "id": "subFolderId",
            "name": DRIVE_FOLDER_FILES_FINAL,
        },
    ]
    mocker.patch(
        "gdrive_sync.api.get_parent_tree",
        return_value=parent_tree,
    )
    drive_file = DriveFileFactory.create(
        file_id="old_file_id",
        name="file.jpg",
        mime_type="image/jpeg",
        resource=resource,
        s3_key=key,
        website=website,
        drive_path="/".join([section["name"] for section in parent_tree]),
    )
    file_result = {
        "id": "y5grfCTHr_12JCgxaoHrGve",
        "name": drive_file.name,
        "mimeType": "image/jpeg",
        "parents": ["subFolderId"],
        "webContentLink": "http://link",
        "createdTime": "2021-07-28T00:06:40.439Z",
        "modifiedTime": "2021-07-29T14:25:19.375Z",
        "md5Checksum": "check-sum-",
        "trashed": False,
    }
    result = process_file_result(file_result, website, replace_file=replace_file)
    count = DriveFile.objects.filter(name=drive_file.name).count()
    assert count == (1 if replace_file else 2)
    if replace_file:
        assert DriveFile.objects.filter(pk=drive_file.file_id).first() is None
        assert result.resource_id == resource.pk
        assert result.s3_key == (None if other_owner else key)
        delete.delay.assert_not_called()


def test_walk_gdrive_folder(mocker):
    """walk_gdrive_folder should yield all expected files"""
    files = [
        [
            {"id": "image1.jpg", "mimeType": "image/jpeg"},
            {"id": "image2.jpg", "mimeType": "image/jpeg"},
            {"id": "subfolder1", "mimeType": DRIVE_MIMETYPE_FOLDER},
            {"id": "subfolder2", "mimeType": DRIVE_MIMETYPE_FOLDER},
        ],
        [
            {"id": "subfolder1a.jpg", "mimeType": "image/jpeg"},
            {"id": "subfolder1b.jpg", "mimeType": "image/jpeg"},
            {"id": "subfolder1_1", "mimeType": DRIVE_MIMETYPE_FOLDER},
        ],
        [
            {"id": "subfolder1_1a.pdf", "mimeType": "application/pdf"},
            {"id": "subfolder1_1b.pdf", "mimeType": "application/pdf"},
        ],
        [
            {"id": "subfolder2a.mp4", "mimeType": "application/pdf"},
            {"id": "subfolder2b.mp4", "mimeType": "application/pdf"},
        ],
    ]
    mock_query_files = mocker.patch(
        "gdrive_sync.api.query_files", side_effect=iter(files)
    )
    assert (list(walk_gdrive_folder("folderId", "field1,field2,field3"))) == [
        item
        for sublist in files
        for item in sublist
        if item["mimeType"] != DRIVE_MIMETYPE_FOLDER
    ]
    assert (
        mock_query_files.call_count == 4
    )  # parent, subfolder1, subfolder1_1, subfolder2


@pytest.fixture
def mock_gdrive_pdf(mocker):
    """Mock reading the metadata of a PDF file with blank metadata"""
    mocker.patch(
        "gdrive_sync.api.GDriveStreamReader",
        return_value=mocker.Mock(read=mocker.Mock(return_value=b"fake_bytes")),
    )
    mocker.patch(
        "gdrive_sync.api.PdfReader",
        return_value=mocker.Mock(metadata={}),
    )


@pytest.mark.parametrize(
    "mime_type", ["application/pdf", "application/vnd.ms-powerpoint"]
)
@pytest.mark.parametrize("with_user", [True, False])
def test_create_gdrive_resource_content(mime_type, mock_get_s3_content_type, with_user):
    """create_resource_from_gdrive should create a WebsiteContent object linked to a DriveFile object"""
    filenames = ["word.docx", "word!.docx", "(word?).docx"]
    deduped_names = ["word_docx", "word_docx2", "word_docx3"]
    website = WebsiteFactory.create()
    user = UserFactory.create() if with_user else None
    user_pk = user.pk if user else None
    for filename, deduped_name in zip(filenames, deduped_names):
        drive_file = DriveFileFactory.create(
            website=website,
            name=filename,
            s3_key=f"test/path/{deduped_name}.docx",
            mime_type=mime_type,
        )
        create_gdrive_resource_content(drive_file, user_pk=user_pk)
        content = WebsiteContent.objects.filter(
            website=website,
            title=filename,
            type="resource",
            is_page_content=True,
        ).first()
        assert content is not None
        assert content.dirpath == "content/resource"
        assert content.filename == deduped_name
        assert content.metadata["file_size"] is not None
        assert content.metadata["file_size"] >= 0
        assert content.metadata["resourcetype"] == RESOURCE_TYPE_DOCUMENT
        assert content.metadata["file_type"] == mime_type
        assert content.metadata["image"] == ""
        assert content.metadata["license"] == "default_license_specificed_in_config"
        assert content.owner_id == user_pk
        assert content.updated_by_id == user_pk
        drive_file.refresh_from_db()
        assert drive_file.resource == content


def test_create_gdrive_resource_content_relation_fields_use_widget_shape(
    ocw_course_config, mock_get_s3_content_type
):
    """An ingested resource's blank relation fields carry the widget's shape.

    A bare [] here is not editable in the CMS: the content form's object
    schema rejects it as a type error and reports it as a required-field
    error on a field that is not required, blocking every save of that
    resource until the value is replaced.
    """
    website = WebsiteFactory.create(
        starter=WebsiteStarterFactory.create(config=ocw_course_config)
    )
    drive_file = DriveFileFactory.create(
        website=website,
        name="lecture1.mp4",
        s3_key="test/path/lecture1_mp4.mp4",
        mime_type="video/mp4",
    )
    create_gdrive_resource_content(drive_file)
    drive_file.refresh_from_db()
    video_files = drive_file.resource.metadata["video_files"]
    for field in ("video_captions_resources", "video_transcript_resources"):
        assert video_files[field] == {"content": [], "website": website.name}


def test_create_gdrive_resource_content_forbidden_name(
    mock_get_s3_content_type, mock_gdrive_pdf
):
    """Content for a google drive file with a forbidden name should have its filename attribute modified"""
    drive_file = DriveFileFactory.create(
        name=f"{CONTENT_FILENAMES_FORBIDDEN[0]}.txt",
        s3_key=f"test/path/{CONTENT_FILENAMES_FORBIDDEN[0]}.txt",
        mime_type="text/plain",
    )
    create_gdrive_resource_content(drive_file)
    drive_file.refresh_from_db()
    assert drive_file.resource.filename not in CONTENT_FILENAMES_FORBIDDEN


def test_create_gdrive_resource_content_preexisting_captions(
    mocker, mock_gdrive_pdf, preexisting_captions_filenames
):
    """
    create_gdrive_resource_content assigns expected filenames AND auto-links
    video_captions_resources / video_transcript_resources on the video resource.
    """
    mocked_get_s3_content_type = mocker.patch("gdrive_sync.api.get_s3_content_type")
    website = WebsiteFactory.create()

    filenames = list(
        zip(
            [
                preexisting_captions_filenames["gdrive"]["video"],
                preexisting_captions_filenames["gdrive"]["captions"],
                preexisting_captions_filenames["gdrive"]["transcript"],
            ],
            [
                preexisting_captions_filenames["website_content"]["video"],
                preexisting_captions_filenames["website_content"]["captions"],
                preexisting_captions_filenames["website_content"]["transcript"],
            ],
            ["video/mp4", "text/vtt", "application/pdf"],
            [
                DRIVE_FOLDER_VIDEOS_FINAL,
                DRIVE_FOLDER_FILES_FINAL,
                DRIVE_FOLDER_FILES_FINAL,
            ],
        )
    )

    for drive_filename, content_filename, content_type, folder in filenames:
        mocked_get_s3_content_type.return_value = content_type
        drive_file = DriveFileFactory.create(
            website=website,
            name=drive_filename,
            s3_key=f"/gdrive_uploads/website/{drive_filename}",
            drive_path=f"website/{folder}",
        )
        create_gdrive_resource_content(drive_file)
        drive_file.refresh_from_db()
        assert drive_file.resource.filename == content_filename

    # After all three are processed, the video resource must have _resource fields set.
    video_filename = preexisting_captions_filenames["website_content"]["video"]
    video_resource = WebsiteContent.objects.get(
        website=website, filename=video_filename
    )

    captions_resource = WebsiteContent.objects.get(
        website=website,
        filename=preexisting_captions_filenames["website_content"]["captions"],
    )
    transcript_resource = WebsiteContent.objects.get(
        website=website,
        filename=preexisting_captions_filenames["website_content"]["transcript"],
    )

    vf = video_resource.metadata.get("video_files", {})
    assert vf.get("video_captions_resources") == {
        "content": [str(captions_resource.text_id)],
        "website": website.name,
    }
    assert vf.get("video_transcript_resources") == {
        "content": [str(transcript_resource.text_id)],
        "website": website.name,
    }


def test_gdrive_pdf_failure(mock_get_s3_content_type, mocker):
    """Non-valid PDFs should raise an error"""
    mocker.patch(
        "gdrive_sync.api.GDriveStreamReader",
        return_value=mocker.Mock(read=mocker.Mock(return_value=b"fake_bytes")),
    )
    mock_log = mocker.patch("gdrive_sync.api.log.exception")
    drive_file = DriveFileFactory.create(
        name="mylecturenotes123.pdf",
        s3_key="test/path/mylecturenotes123.pdf",
        mime_type="application/pdf",
    )
    create_gdrive_resource_content(drive_file)
    drive_file.refresh_from_db()
    assert drive_file.status == DriveFileStatus.FAILED
    mock_log.assert_called_once_with(
        "Could not create a resource from Google Drive file %s because it is not a valid PDF",
        drive_file.file_id,
    )


@pytest.mark.parametrize("mytitle", ["", "MyTitle"])
def test_create_gdrive_pdf(mock_get_s3_content_type, mocker, mytitle):
    """PDFs that have a non-blank title in the metadata should use that title in the resource"""
    mocker.patch(
        "gdrive_sync.api.GDriveStreamReader",
        return_value=mocker.Mock(read=mocker.Mock(return_value=b"fake_bytes")),
    )
    mocker.patch(
        "gdrive_sync.api.PdfReader",
        return_value=mocker.Mock(metadata={"/Title": mytitle}),
    )
    drive_file = DriveFileFactory.create(
        name="mylecturenotes123.pdf",
        s3_key="test/path/mylecturenotes123.pdf",
        mime_type="application/pdf",
    )
    create_gdrive_resource_content(drive_file)
    drive_file.refresh_from_db()
    assert drive_file.resource.title == (mytitle or drive_file.name)


def test_create_gdrive_pdf_no_metadata(mock_get_s3_content_type, mocker):
    """PDFs that have missing metadata should use the file name for the resource title"""
    mocker.patch(
        "gdrive_sync.api.GDriveStreamReader",
        return_value=mocker.Mock(read=mocker.Mock(return_value=b"fake_bytes")),
    )
    mocker.patch(
        "gdrive_sync.api.PdfReader",
        return_value=mocker.Mock(metadata=None),
    )
    drive_file = DriveFileFactory.create(
        name="mylecturenotes123.pdf",
        s3_key="test/path/mylecturenotes123.pdf",
        mime_type="application/pdf",
    )
    create_gdrive_resource_content(drive_file)
    drive_file.refresh_from_db()
    assert drive_file.resource.title == drive_file.name


def test_create_gdrive_transcript_pdf_ignores_metadata_title(
    mock_get_s3_content_type, mocker
):
    """
    Transcript PDFs should use the file name for the resource title even when
    the PDF has its own metadata title, since the file name carries language/
    locale info (e.g. "-fr") that the PDF's own title metadata doesn't.
    """
    mock_get_pdf_title = mocker.patch("gdrive_sync.api.get_pdf_title")
    drive_file = DriveFileFactory.create(
        name="lecture1_transcript-fr.pdf",
        s3_key="test/path/lecture1_transcript-fr.pdf",
        mime_type="application/pdf",
    )
    create_gdrive_resource_content(drive_file)
    drive_file.refresh_from_db()
    assert drive_file.resource.title == drive_file.name
    mock_get_pdf_title.assert_not_called()


@pytest.mark.parametrize(
    "name",
    ["lecture1_Transcript-fr.pdf", "lecture1_TRANSCRIPT-fr.pdf"],
)
def test_create_gdrive_transcript_pdf_ignores_metadata_title_mixed_case(
    mock_get_s3_content_type, mocker, name
):
    """The transcript filename check is case-insensitive."""
    mock_get_pdf_title = mocker.patch("gdrive_sync.api.get_pdf_title")
    drive_file = DriveFileFactory.create(
        name=name,
        s3_key=f"test/path/{name}",
        mime_type="application/pdf",
    )
    create_gdrive_resource_content(drive_file)
    drive_file.refresh_from_db()
    assert drive_file.resource.title == drive_file.name
    mock_get_pdf_title.assert_not_called()


def test_create_gdrive_resource_content_update(mock_get_s3_content_type):
    """create_resource_from_gdrive should update a WebsiteContent object linked to a DriveFile object"""
    content = WebsiteContentFactory.create(file="test/path/old.doc")
    drive_file = DriveFileFactory.create(
        website=content.website, s3_key="test/path/word.docx", resource=content
    )
    assert content.file != drive_file.s3_key
    create_gdrive_resource_content(drive_file)
    content.refresh_from_db()
    drive_file.refresh_from_db()
    assert content.file == drive_file.s3_key
    assert drive_file.resource == content


@pytest.mark.parametrize(
    "name",
    ["lecture1_transcript-fr.pdf", "lecture1_Transcript-fr.pdf"],
)
def test_create_gdrive_resource_content_update_transcript_pdf_ignores_metadata_title(
    mock_get_s3_content_type, mocker, name
):
    """Updating a transcript PDF resource should not pick up its metadata title, case-insensitively."""
    mock_get_pdf_title = mocker.patch("gdrive_sync.api.get_pdf_title")
    content = WebsiteContentFactory.create(file="test/path/old.pdf", title="Old Title")
    drive_file = DriveFileFactory.create(
        website=content.website,
        name=name,
        s3_key=f"test/path/{name}",
        resource=content,
    )
    create_gdrive_resource_content(drive_file)
    content.refresh_from_db()
    assert content.title == "Old Title"
    mock_get_pdf_title.assert_not_called()


def test_create_gdrive_resource_content_error(mocker):
    """create_resource_from_gdrive should log an exception, update status if something goes wrong"""
    mocker.patch(
        "gdrive_sync.api.get_s3_content_type",
        side_effect=Exception("Could not determine resource type"),
    )
    mock_log = mocker.patch("gdrive_sync.api.log.exception")
    content = WebsiteContentFactory.create()
    drive_file = DriveFileFactory.create(
        website=content.website, s3_key="test/path/word.docx", resource=content
    )
    create_gdrive_resource_content(drive_file)
    content.refresh_from_db()
    drive_file.refresh_from_db()
    assert drive_file.status == DriveFileStatus.FAILED
    assert drive_file.sync_error == (
        f"Could not create a resource from Google Drive file {drive_file.name}"
    )
    mock_log.assert_called_once_with(
        "Error creating resource for drive file %s", drive_file.file_id
    )


@pytest.mark.parametrize("account_id", [None, "accountid123"])
@pytest.mark.parametrize("region", [None, "us-west-1"])
@pytest.mark.parametrize("role_name", [None, "test-role"])
def test_transcode_gdrive_video(settings, mocker, account_id, region, role_name):
    """transcode_gdrive_video should create Video object and call create_media_convert_job"""
    settings.AWS_ACCOUNT_ID = account_id
    settings.AWS_REGION = region
    settings.AWS_ROLE_NAME = role_name
    mock_convert_job = mocker.patch("gdrive_sync.api.create_media_convert_job")
    drive_file = DriveFileFactory.create()
    transcode_gdrive_video(drive_file)
    drive_file.refresh_from_db()
    if account_id and region and role_name:
        assert drive_file.video.source_key == drive_file.s3_key
        mock_convert_job.assert_called_once_with(drive_file.video)
    else:
        assert drive_file.video is None
        mock_convert_job.assert_not_called()


@pytest.mark.parametrize(
    "prior_status",
    [VideoJobStatus.CREATED, VideoJobStatus.FAILED],
)
def test_transcode_gdrive_video_prior_job(settings, mocker, prior_status):
    """create_media_convert_job should be called only if the prior job failed"""
    settings.AWS_ACCOUNT_ID = "accountABC"
    settings.AWS_REGION = "us-east-1"
    settings.AWS_ROLE_NAME = "roleDEF"
    mock_convert_job = mocker.patch("gdrive_sync.api.create_media_convert_job")
    video = VideoFactory.create()
    drive_file = DriveFileFactory.create(
        website=video.website, video=video, s3_key=video.source_key
    )
    VideoJobFactory.create(video=video, status=prior_status)
    transcode_gdrive_video(drive_file)
    drive_file.refresh_from_db()
    if prior_status != VideoJobStatus.CREATED:
        mock_convert_job.assert_called_once_with(drive_file.video)
    else:
        mock_convert_job.assert_not_called()


def test_transcode_gdrive_video_error(settings, mocker):
    """Video status should be set to failure if a client error occurs"""
    settings.AWS_ACCOUNT_ID = "accountABC"
    settings.AWS_REGION = "us-east-1"
    settings.AWS_ROLE_NAME = "roleDEF"
    mocker.patch(
        "gdrive_sync.api.create_media_convert_job",
        side_effect=ClientError({"Error": {}}, "transcode"),
    )
    mock_log = mocker.patch("gdrive_sync.api.log.exception")
    mocker.patch("content_sync.decorators.sleep")
    drive_file = DriveFileFactory.create()
    with pytest.raises(ClientError):
        transcode_gdrive_video(drive_file)
    drive_file.refresh_from_db()
    # retry_on_failure runs the function once per retry
    assert (
        mock_log.call_args_list
        == [
            mocker.call(
                "Error creating transcode job for %s", drive_file.video.source_key
            )
        ]
        * settings.CONTENT_SYNC_RETRIES
    )
    assert drive_file.video.status == VideoStatus.FAILED
    assert drive_file.sync_error.startswith(
        f"Error transcoding video {drive_file.name}:"
    )


@pytest.mark.parametrize(
    ("shared_id", "parent_id", "folder"),
    [
        [None, "def456", None],  # noqa: PT007
        ["", "def456", None],  # noqa: PT007
        ["abc123", None, "abc123"],  # noqa: PT007
        ["abc123", "", "abc123"],  # noqa: PT007
        ["abc123", "def456", "def456"],  # noqa: PT007
    ],
)
def test_gdrive_root_url(settings, shared_id, parent_id, folder):
    """gdrive_root_url should return the expected URL"""
    settings.DRIVE_SERVICE_ACCOUNT_CREDS = {"creds": True}
    settings.DRIVE_UPLOADS_PARENT_FOLDER_ID = parent_id
    settings.DRIVE_SHARED_ID = shared_id
    assert gdrive_root_url() == (
        f"https://drive.google.com/drive/folders/{folder}/" if folder else None
    )


@pytest.mark.parametrize(
    ("file_errors", "site_errors", "status"),
    [
        [[None, None], None, WebsiteSyncStatus.COMPLETE],  # noqa: PT007
        [  # noqa: PT007
            [None, None],
            ["Error querying files_final folder"],
            WebsiteSyncStatus.ERRORS,
        ],
        [[], [], WebsiteSyncStatus.COMPLETE],  # noqa: PT007
        [[], ["Error querying Google Drive"], WebsiteSyncStatus.FAILED],  # noqa: PT007
        [["Could not sync to S3", None], [], WebsiteSyncStatus.ERRORS],  # noqa: PT007
        [  # noqa: PT007
            ["Could not sync to S3", None],
            ["Could not query videos_final"],
            WebsiteSyncStatus.ERRORS,
        ],
        [  # noqa: PT007
            ["Could not sync to S3", "Could not create resource"],
            [],
            WebsiteSyncStatus.FAILED,
        ],
    ],
)
def test_update_sync_status(file_errors, site_errors, status):
    """update_sync_status should update the website sync_status field as expected"""
    now = now_in_utc()
    website = WebsiteFactory.create(
        synced_on=now, sync_status=WebsiteSyncStatus.PROCESSING, sync_errors=site_errors
    )
    for error in file_errors:
        DriveFileFactory.create(
            website=website,
            sync_error=error,
            sync_dt=now,
            resource=(
                WebsiteContentFactory.create(
                    type=CONTENT_TYPE_RESOURCE, website=website
                )
                if not error
                else None
            ),
            status=(
                DriveFileStatus.COMPLETE if error is None else DriveFileStatus.FAILED
            ),
        )
    DriveFileFactory.create(
        website=website,
        sync_dt=now_in_utc() + timedelta(seconds=10),
        resource=WebsiteContentFactory.create(
            type=CONTENT_TYPE_RESOURCE, website=website
        ),
    )
    update_sync_status(website, now)
    website.refresh_from_db()
    assert website.sync_status == status
    assert sorted(website.sync_errors) == sorted(
        [error for error in file_errors if error] + (site_errors or [])
    )


@pytest.mark.parametrize("chunk_size", [1, 2, 3])
def test_gdrive_stream_reader(mocker, mock_service, chunk_size):
    """The GDriveStreamReader should return the expected bytes"""
    expected_bytes = [b"a", b"b", b"c"]
    bytes_idx = 0

    mock_resp = mocker.Mock(status=200)
    mocker.patch(
        "googleapiclient.http._retry_request", return_value=(mock_resp, b"abc")
    )
    reader = GDriveStreamReader(DriveFileFactory.build())

    def mock_next_chunk():
        """Overwrite the MediaIoBaseDownload.next_chunk function for testing purposes"""
        reader.downloader._fd.write(  # noqa: SLF001
            b"".join(expected_bytes[bytes_idx : bytes_idx + chunk_size])
        )
        return MediaDownloadProgress(bytes_idx + chunk_size, 3), bytes_idx >= 2

    reader.downloader.next_chunk = mock_next_chunk

    for i in range(0, 3, chunk_size):
        bytes_read = reader.read(amount=chunk_size)
        bytes_idx += chunk_size
        assert reader.downloader._chunksize == chunk_size  # noqa: SLF001
        assert bytes_read == b"".join(expected_bytes[i : i + chunk_size])


@pytest.fixture
def rename_setup(settings, ocw_course_config, mocker):
    """Create the source PDF and isolate S3 and Git sync"""
    settings.ENVIRONMENT = "test"
    settings.AWS_STORAGE_BUCKET_NAME = "test-bucket"
    site = WebsiteFactory.create(starter__config=ocw_course_config)
    source = WebsiteContentFactory.create(
        website=site,
        type=CONTENT_TYPE_RESOURCE,
        file=f"{site.s3_path}/old_name.pdf",
        filename="old_name_pdf",
    )
    drive_file = DriveFileFactory.create(
        website=source.website, resource=source, s3_key=source.file.name
    )
    backend = mocker.patch.object(api, "get_sync_backend")
    with mock_aws():
        bucket = setup_s3_test_file_bucket(settings, drive_file.s3_key)
        yield drive_file, bucket, backend


@pytest.fixture(params=[True, False], ids=["with_drive_file", "without_drive_file"])
def rename_destination(rename_setup, request):
    """Occupy the new key with a distinct resource and different bytes"""
    drive_file, bucket, _ = rename_setup
    site = drive_file.website
    key = f"{site.s3_path}/new_name.pdf"
    destination = WebsiteContentFactory.create(
        website=site, type=CONTENT_TYPE_RESOURCE, file=key
    )
    if request.param:
        DriveFileFactory.create(
            website=site,
            resource=destination,
            s3_key=key,
            name="new_name.pdf",
            mime_type="application/pdf",
            status=DriveFileStatus.COMPLETE,
        )
    bucket.put_object(Key=key, Body=b"destination")
    return destination


def _page_linking_to(resource):
    site = resource.website
    page = SiteConfig(site.starter.config).find_item_by_name(CONTENT_TYPE_PAGE)
    body = next(field for field in page.fields if field["name"] == "body")
    data = generate_related_content_data(site.starter, body, resource.text_id, site)
    return WebsiteContentFactory.create(website=site, type=page.name, **data)


def _video_using_transcript(resource):
    site = resource.website
    video = create_video_resource(site, "lecture_mp4", transcripts=[resource.text_id])
    sync_website_content_references(video)
    return video


def _bucket_contents(bucket):
    return {obj.key: obj.get()["Body"].read() for obj in bucket.objects.all()}


def _rename_and_check_move(drive_file, bucket, *, commit_user=None):
    source = drive_file.resource
    original = bucket.Object(drive_file.s3_key).get()["Body"].read()
    rename_file(source.text_id, "new_name.pdf", commit_user=commit_user)

    source.refresh_from_db()
    drive_file.refresh_from_db()
    assert source.deleted is None
    assert drive_file.resource_id == source.pk
    expected_key = f"{source.website.s3_path}/new_name.pdf"
    assert source.file.name == drive_file.s3_key == expected_key
    assert source.filename == "new_name"
    assert _bucket_contents(bucket) == {drive_file.s3_key: original}


def _assert_rename_rejected(rename_setup, destination, message):
    drive_file, bucket, backend = rename_setup
    files = WebsiteContent.objects.filter(
        pk__in=[drive_file.resource_id, destination.pk]
    ).values("pk", "file", "filename", "drivefile__pk", "drivefile__s3_key")
    records = list(files.order_by("pk"))
    contents = _bucket_contents(bucket)

    with pytest.raises(ValueError, match=message) as exc:
        rename_file(drive_file.resource.text_id, Path(destination.file.name).name)

    assert list(files.order_by("pk")) == records
    assert _bucket_contents(bucket) == contents
    backend.assert_not_called()
    return str(exc.value)


def test_rename_file(rename_setup, settings):
    """Renaming to an unused filename leaves the change pending."""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    drive_file, bucket, backend = rename_setup
    _rename_and_check_move(drive_file, bucket, commit_user=drive_file.website.owner)
    backend.assert_not_called()


def test_rename_file_keeps_the_file_public(rename_setup):
    """The renamed file should be readable by anyone, as when it was uploaded"""
    drive_file, bucket, _ = rename_setup
    rename_file(drive_file.resource.text_id, "new_name.pdf")
    drive_file.refresh_from_db()
    assert Storage(bucket.meta.client, bucket.name).is_public(drive_file.s3_key)


def test_rename_file_strips_only_the_extension(rename_setup):
    """Trailing letters shared with the extension stay in the filename."""
    drive_file, _, _ = rename_setup
    rename_file(drive_file.resource.text_id, "transcript.txt")
    drive_file.refresh_from_db()
    assert drive_file.s3_key == f"{drive_file.website.s3_path}/transcript.txt"
    assert drive_file.resource.filename == "transcript"


def test_rename_file_keeps_the_file_public(rename_setup):
    """The bucket policy covers only courses/, so other files need a public ACL."""
    drive_file, bucket, _ = rename_setup
    bucket.put_object(Key=drive_file.s3_key, Body=b"source", ACL="public-read")

    rename_file(drive_file.resource.text_id, "new_name.pdf")

    drive_file.refresh_from_db()
    grants = bucket.Object(drive_file.s3_key).Acl().grants
    readers = [g["Grantee"].get("URI") for g in grants if g["Permission"] == "READ"]
    assert readers == ["http://acs.amazonaws.com/groups/global/AllUsers"]


def test_rename_file_rejects_extensionless_overwrite(rename_setup, settings):
    """Reject an extensionless overwrite before syncing the deletion."""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    drive_file, _, backend = rename_setup
    site = drive_file.website
    destination = WebsiteContentFactory.create(
        website=site, type=CONTENT_TYPE_RESOURCE, file=f"{site.s3_path}/makefile"
    )

    with pytest.raises(ValueError, match="name and an extension"):
        rename_file(drive_file.resource.text_id, "makefile", commit_user=site.owner)

    backend.assert_not_called()
    destination.refresh_from_db()
    assert destination.deleted is None


@pytest.mark.parametrize(
    "filename", ["lecture", "lecture.", "!!!", "!!!.pdf", "!!!.tar.gz"]
)
def test_rename_file_rejects_invalid_filename(rename_setup, filename):
    """Require both a nonempty slug and an extension."""
    drive_file, _, _ = rename_setup
    with pytest.raises(ValueError, match="name and an extension"):
        rename_file(drive_file.resource.text_id, filename)


def test_rename_file_same_name(rename_setup):
    """The source cannot overwrite itself"""
    drive_file, _, _ = rename_setup
    message = "New filename is the same as the existing filename"
    _assert_rename_rejected(rename_setup, drive_file.resource, message)


def _store_as_video(drive_file, bucket, *, page_file):
    """Store the Drive file as a video original and set the file its page uses."""
    site, resource = drive_file.website, drive_file.resource
    bucket.Object(drive_file.s3_key).delete()
    drive_file.s3_key = f"gdrive_uploads/{site.name}/{drive_file.file_id}/lecture.mp4"
    drive_file.mime_type = "video/mp4"
    drive_file.drive_path = f"{site.short_id}/{DRIVE_FOLDER_VIDEOS_FINAL}"
    drive_file.save()
    resource.file = page_file
    resource.save()
    for key in filter(None, [drive_file.s3_key, page_file]):
        bucket.put_object(Key=key, Body=key.encode())


@pytest.mark.parametrize("page_file", ["copy", "original", "none"])
def test_rename_file_rejects_video(rename_setup, page_file):
    """Reject a video before, during and after transcoding, and change nothing."""
    drive_file, bucket, _ = rename_setup
    site, resource = drive_file.website, drive_file.resource
    page_file = {
        "copy": f"{site.s3_path}/lecture_360p_16_9.mp4",
        "original": f"gdrive_uploads/{site.name}/{drive_file.file_id}/lecture.mp4",
        "none": "",
    }[page_file]
    _store_as_video(drive_file, bucket, page_file=page_file)
    original_key, contents = drive_file.s3_key, _bucket_contents(bucket)

    with pytest.raises(ValueError, match="This would rename the original file"):
        rename_file(resource.text_id, "renamed.mp4")

    drive_file.refresh_from_db()
    resource.refresh_from_db()
    assert drive_file.s3_key == original_key
    assert resource.file.name == page_file
    assert _bucket_contents(bucket) == contents


def test_rename_file_allows_video_type_outside_videos_folder(rename_setup):
    """A video uploaded as a plain file is published from its own key."""
    drive_file, bucket, _ = rename_setup
    drive_file.mime_type = "video/mpeg"
    drive_file.drive_path = f"{drive_file.website.short_id}/{DRIVE_FOLDER_FILES_FINAL}"
    drive_file.save()
    _rename_and_check_move(drive_file, bucket)


def test_rename_file_rejects_file_outside_the_site_folder(rename_setup):
    """Only the site's folder is published, so its page must not point elsewhere."""
    drive_file, bucket, _ = rename_setup
    site, resource = drive_file.website, drive_file.resource
    drive_file.s3_key = f"{site.s3_path}-old/old_name.pdf"
    drive_file.save()
    resource.file = f"{site.s3_path}/page_name.pdf"
    resource.save()
    bucket.put_object(Key=drive_file.s3_key, Body=b"drive file")
    message = f"outside {site.s3_path}/, the only folder this site publishes"
    _assert_rename_rejected(rename_setup, resource, message)


def _drive_file_and_resource(drive_file):
    """Return the database values a rename changes"""
    return (
        DriveFile.objects.values_list("s3_key").get(pk=drive_file.pk),
        WebsiteContent.objects.values_list("file", "filename").get(
            pk=drive_file.resource_id
        ),
    )


def test_rename_file_undoes_everything_when_the_copy_fails(rename_setup, s3_requests):
    """A copy that S3 refuses should leave the file and both records as they were"""
    drive_file, bucket, _ = rename_setup
    records, contents = _drive_file_and_resource(drive_file), _bucket_contents(bucket)
    s3_requests.refuse("CopyObject")

    with pytest.raises(ClientError):
        rename_file(drive_file.resource.text_id, "new_name.pdf")

    assert _drive_file_and_resource(drive_file) == records
    assert _bucket_contents(bucket) == contents


def test_rename_file_undoes_everything_when_the_delete_fails(rename_setup, s3_requests):
    """
    A delete that S3 refuses should leave both records on the original file.

    The copy is already made by then, and it stays in the bucket.
    """
    drive_file, bucket, _ = rename_setup
    records, contents = _drive_file_and_resource(drive_file), _bucket_contents(bucket)
    s3_requests.refuse("DeleteObject")

    with pytest.raises(ClientError):
        rename_file(drive_file.resource.text_id, "new_name.pdf")

    assert _drive_file_and_resource(drive_file) == records
    copy = {f"{drive_file.website.s3_path}/new_name.pdf": contents[drive_file.s3_key]}
    assert _bucket_contents(bucket) == contents | copy


def test_rename_file_saves_before_touching_the_file(rename_setup, mocker):
    """A failed save should leave the file where the records say it is"""
    drive_file, bucket, _ = rename_setup
    contents = _bucket_contents(bucket)
    mocker.patch.object(WebsiteContent, "save", side_effect=DatabaseError)

    with pytest.raises(DatabaseError):
        rename_file(drive_file.resource.text_id, "new_name.pdf")

    assert _bucket_contents(bucket) == contents


def test_rename_file_keeps_the_content_type(rename_setup):
    """Browsers open the renamed file the same way"""
    drive_file, bucket, _ = rename_setup
    bucket.put_object(Key=drive_file.s3_key, Body=b"pdf", ContentType="application/pdf")
    rename_file(drive_file.resource.text_id, "new_name.pdf")
    drive_file.refresh_from_db()
    assert bucket.Object(drive_file.s3_key).content_type == "application/pdf"


def test_rename_file_to_its_current_key_keeps_the_file(
    rename_setup, s3_requests, settings
):
    """Renaming to the name the file already has in S3 should change nothing"""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    drive_file, bucket, backend = rename_setup
    site = drive_file.website
    # The resource has another path, and the file's belongs to an unused resource
    WebsiteContent.objects.filter(pk=drive_file.resource_id).update(
        file=f"{site.s3_path}/other.pdf"
    )
    unused = WebsiteContentFactory.create(
        website=site, type=CONTENT_TYPE_RESOURCE, file=drive_file.s3_key
    )
    records, contents = _drive_file_and_resource(drive_file), _bucket_contents(bucket)

    with pytest.raises(ValueError, match="same as the existing filename"):
        rename_file(drive_file.resource.text_id, "old_name.pdf", commit_user=site.owner)

    assert _drive_file_and_resource(drive_file) == records
    assert _bucket_contents(bucket) == contents
    assert WebsiteContent.objects.filter(pk=unused.pk).exists()
    backend.assert_not_called()
    assert s3_requests.copies == []
    assert s3_requests.deleted == []


@pytest.mark.parametrize("key_prefix", ["", "/"], ids=["key", "key_with_slash"])
@pytest.mark.parametrize("path_prefix", ["", "/"], ids=["path", "path_with_slash"])
def test_rename_file_to_the_resource_path(rename_setup, key_prefix, path_prefix):
    """The resource's own path is not free, even when its file has another key"""
    drive_file, bucket, _ = rename_setup
    drive_file.s3_key = f"{key_prefix}{drive_file.s3_key}"
    drive_file.save()
    bucket.put_object(Key=drive_file.s3_key, Body=b"drive file")
    resource = drive_file.resource
    resource.file = f"{path_prefix}{drive_file.website.s3_path}/other.pdf"
    resource.save()
    message = "New filename is the same as the existing filename"
    _assert_rename_rejected(rename_setup, resource, message)


def test_rename_file_with_another_path(rename_setup):
    """Other files can be renamed when their resource has another path"""
    drive_file, bucket, _ = rename_setup
    resource = drive_file.resource
    resource.file = f"{drive_file.website.s3_path}/other.pdf"
    resource.save()
    _rename_and_check_move(drive_file, bucket)


def test_rename_file_keeps_a_video_download(rename_setup):
    """A video page links to a smaller copy, which renaming the original would unlink"""
    drive_file, bucket, _ = rename_setup
    site, resource = drive_file.website, drive_file.resource
    drive_file.s3_key = f"gdrive_uploads/{site.name}/drive-id/lecture.mp4"
    drive_file.mime_type = "video/mp4"
    drive_file.drive_path = f"{site.short_id}/{DRIVE_FOLDER_VIDEOS_FINAL}"
    drive_file.save()
    resource.file = f"{site.s3_path}/lecture_360p_16_9.mp4"
    resource.save()
    bucket.put_object(Key=drive_file.s3_key, Body=b"original")
    bucket.put_object(Key=resource.file.name, Body=b"smaller copy")
    records, contents = _drive_file_and_resource(drive_file), _bucket_contents(bucket)

    with pytest.raises(ValueError, match="Not renaming the original video"):
        rename_file(resource.text_id, "renamed.mp4")

    assert _drive_file_and_resource(drive_file) == records
    assert _bucket_contents(bucket) == contents


@pytest.mark.parametrize("case", ["same_site", "cross_site", "other_site_only"])
def test_rename_file_shared_destination(rename_setup, case):
    """Reject a destination shared by resources or owned by another site."""
    source, bucket, _ = rename_setup
    site = source.website
    key = f"{site.s3_path}/new_name.pdf"
    if case != "other_site_only":
        WebsiteContentFactory.create(website=site, type=CONTENT_TYPE_RESOURCE, file=key)
    owner = site if case == "same_site" else WebsiteFactory.create()
    destination = WebsiteContentFactory.create(
        website=owner, type=CONTENT_TYPE_RESOURCE, file=f"/{key}"
    )
    DriveFileFactory.create(website=owner, resource=destination, s3_key=key)
    bucket.put_object(Key=key, Body=b"destination")

    error = _assert_rename_rejected(
        rename_setup, destination, "Destination file is shared"
    )
    assert owner.name in error
    assert destination.text_id in error


@pytest.mark.parametrize("prefix", ["", "/"], ids=["plain", "leading_slash"])
def test_rename_file_overwrites_unused_destination(
    rename_setup, rename_destination, prefix, settings
):
    """A page linking to the source does not block replacement of the destination"""
    settings.CONTENT_SYNC_BACKEND = ""
    drive_file, bucket, backend = rename_setup
    rename_destination.file = f"{prefix}{rename_destination.file.name}"
    rename_destination.save(update_fields=["file"])
    _page_linking_to(drive_file.resource)
    _rename_and_check_move(drive_file, bucket)
    assert WebsiteContent.deleted_objects.filter(pk=rename_destination.pk).exists()
    backend.assert_not_called()


@pytest.mark.parametrize("rename_destination", [True], indirect=True)
def test_non_page_overwrite_can_share_filename(
    rename_setup, rename_destination, settings
):
    """The unique page filename constraint does not apply to a non-page source."""
    settings.CONTENT_SYNC_BACKEND = ""
    drive_file, _, backend = rename_setup
    source = drive_file.resource
    WebsiteContentFactory.create(
        website=source.website,
        is_page_content=True,
        dirpath=source.dirpath,
        filename="new_name",
    )

    rename_file(source.text_id, "new_name.pdf", commit_user=source.website.owner)

    source.refresh_from_db()
    assert source.filename == "new_name"
    backend.assert_not_called()


@pytest.fixture
def overwritten_destination(rename_setup, rename_destination):
    """Overwrite a Drive-backed resource and reload its DriveFile."""
    source, bucket, _ = rename_setup
    _rename_and_check_move(source, bucket)
    destination = DriveFile.objects.get(resource=rename_destination)
    assert destination.s3_key is None
    return source, destination, bucket, _bucket_contents(bucket)


def _assert_renamed_file_intact(source, bucket, expected):
    assert _bucket_contents(bucket) == expected
    renamed_key = source.s3_key
    source.refresh_from_db()
    assert source.resource.deleted is None
    assert source.resource.file.name == source.s3_key == renamed_key


@pytest.mark.parametrize("rename_destination", [True], indirect=True)
def test_rename_file_survives_destination_edit(overwritten_destination, mocker):
    """Editing the original Drive file uploads it to a separate key."""
    source, destination, bucket, expected = overwritten_destination
    mocker.patch.object(api, "GDriveStreamReader", return_value=BytesIO(b"edited"))
    mocker.patch.object(api, "get_pdf_title", return_value=destination.name)

    api.stream_to_s3(destination)
    create_gdrive_resource_content(destination)

    destination.refresh_from_db()
    assert destination.status == DriveFileStatus.COMPLETE
    assert destination.s3_key != source.s3_key
    assert destination.resource.file.name == destination.s3_key
    expected[destination.s3_key] = b"edited"
    _assert_renamed_file_intact(source, bucket, expected)


@pytest.mark.parametrize("rename_destination", [True], indirect=True)
@pytest.mark.parametrize("prefix", ["", "/"], ids=["plain", "leading_slash"])
def test_destination_edit_skips_occupied_suffix(
    overwritten_destination, mocker, prefix
):
    """A re-upload must preserve both the renamed file and a Studio-only file."""
    source, destination, bucket, expected = overwritten_destination
    base = f"{source.website.s3_path}/new_name"
    WebsiteContentFactory.create(
        website=source.website, type=CONTENT_TYPE_RESOURCE, file=f"{prefix}{base}2.pdf"
    )
    bucket.put_object(Key=f"{base}2.pdf", Body=b"studio")
    mocker.patch.object(api, "GDriveStreamReader", return_value=BytesIO(b"edited"))

    api.stream_to_s3(destination)

    assert destination.s3_key == f"{base}3.pdf"
    expected.update({f"{base}2.pdf": b"studio", f"{base}3.pdf": b"edited"})
    _assert_renamed_file_intact(source, bucket, expected)


@pytest.mark.parametrize("rename_destination", [True], indirect=True)
def test_rename_file_survives_destination_delete(overwritten_destination):
    """Deleting the original Drive file leaves the renamed object intact."""
    source, destination, bucket, expected = overwritten_destination
    destination_id = destination.pk
    api.delete_drive_file(destination, sync_datetime=now_in_utc())
    assert not DriveFile.objects.filter(pk=destination_id).exists()
    _assert_renamed_file_intact(source, bucket, expected)


def test_rename_file_survives_failed_upload(rename_setup, mocker):
    """A failed upload holding the new key re-uploads to a separate key."""
    source, bucket, _ = rename_setup
    failed = DriveFileFactory.create(
        website=source.website,
        s3_key=f"{source.website.s3_path}/new_name.pdf",
        name="new_name.pdf",
        mime_type="application/pdf",
        status=DriveFileStatus.FAILED,
    )
    _rename_and_check_move(source, bucket)
    expected = _bucket_contents(bucket)
    mocker.patch.object(api, "GDriveStreamReader", return_value=BytesIO(b"failed"))

    failed.refresh_from_db()
    api.stream_to_s3(failed)

    assert failed.s3_key != source.s3_key
    expected[failed.s3_key] = b"failed"
    _assert_renamed_file_intact(source, bucket, expected)


@pytest.mark.parametrize("link_to", [_page_linking_to, _video_using_transcript])
def test_rename_file_in_use(rename_setup, rename_destination, link_to):
    """Reject a referenced destination before changing either file"""
    referrer = link_to(rename_destination)
    error = _assert_rename_rejected(
        rename_setup, rename_destination, "Not renaming file due to dependencies"
    )
    assert referrer.text_id in error


@pytest.mark.parametrize("rename_destination", [True], indirect=True)
def test_rename_file_in_use_with_leading_slash(rename_setup, rename_destination):
    """Reject a referenced resource whose file path starts with a slash."""
    rename_destination.file = f"/{rename_destination.file.name}"
    rename_destination.save(update_fields=["file"])
    _page_linking_to(rename_destination)

    _assert_rename_rejected(
        rename_setup, rename_destination, "Not renaming file due to dependencies"
    )


@pytest.mark.parametrize("deleted_drive_files_count", [0, 5, 10])
def test_find_missing_files(deleted_drive_files_count):
    """find_missing_files should return files that are missing from files param."""
    website = WebsiteFactory.create()
    drive_files = DriveFileFactory.create_batch(10, website=website)
    deleted_drive_files = drive_files[:deleted_drive_files_count]
    existing_drive_files = drive_files[deleted_drive_files_count:]
    files = [{"id": file.file_id} for file in existing_drive_files]

    missing_files_result = api.find_missing_files(files, website)

    deleted_file_ids = [file.file_id for file in deleted_drive_files]
    missing_files_result_ids = [file.file_id for file in missing_files_result]
    assert len(deleted_drive_files) == len(missing_files_result)
    assert all(file_id in deleted_file_ids for file_id in missing_files_result_ids)


@pytest.mark.parametrize("with_resource", [False, True])
@pytest.mark.parametrize("is_used_in_content", [False, True])
@pytest.mark.parametrize("with_user", [False, True])
def test_delete_drive_file(storage, with_resource, is_used_in_content, with_user):
    """delete_drive_file should delete the file and resource only if resource is not being used"""
    for starter, item, field in all_starters_items_fields():
        website = WebsiteFactory.create(starter=starter)
        drive_file = DriveFileFactory.create(website=website)

        user = UserFactory.create() if with_user else None
        user_pk = user.pk if user else None

        content_data = None
        if with_resource:
            resource = WebsiteContentFactory.create(
                type=CONTENT_TYPE_RESOURCE,
                website=website,
            )
            drive_file.resource = resource
            drive_file.save()

        if with_resource and is_used_in_content:
            content_data = generate_related_content_data(
                starter,
                field,
                resource.text_id,
                website,
            )
            if content_data:
                content = WebsiteContentFactory.create(
                    **content_data,
                    type=item.name,
                    website=website,
                )

        api.delete_drive_file(
            drive_file, sync_datetime=website.synced_on, user_pk=user_pk
        )

        drive_file_exists = DriveFile.objects.filter(
            file_id=drive_file.file_id
        ).exists()
        if with_resource:
            resource_exists = WebsiteContent.objects.filter(pk=resource.id).exists()

        if with_resource and content_data:
            assert WebsiteContent.objects.filter(pk=content.id).exists()
            assert resource_exists
            assert drive_file_exists
        elif with_resource:
            assert not drive_file_exists
            assert not resource_exists
            assert WebsiteContent.all_objects.get(pk=resource.id).updated_by == user
        else:
            assert not drive_file_exists


@pytest.mark.django_db
def test_link_resource_to_video_appends_second_language():
    """Second-language caption appended to content list; first-language entry preserved."""
    website = WebsiteFactory.create()

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        metadata={"resourcetype": "Video", "video_files": {}},
    )
    caption_en = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_vtt",
        file=f"courses/{website.name}/lecture1_captions.vtt",
    )
    caption_fr = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions-fr-ca_vtt",
        file=f"courses/{website.name}/lecture1_captions-fr-CA.vtt",
    )

    # Link English first
    _link_resource_to_video(caption_en, video, settings.YT_FIELD_CAPTIONS_RESOURCES)
    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert vf["video_captions_resources"]["content"] == [str(caption_en.text_id)]

    # Link French — must append, not overwrite
    _link_resource_to_video(caption_fr, video, settings.YT_FIELD_CAPTIONS_RESOURCES)
    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert str(caption_en.text_id) in vf["video_captions_resources"]["content"]
    assert str(caption_fr.text_id) in vf["video_captions_resources"]["content"]
    assert len(vf["video_captions_resources"]["content"]) == 2

    # Legacy _file fields in stored metadata are never written by gdrive linking
    assert "video_captions_file" not in vf


@pytest.mark.django_db
def test_link_resource_to_video_syncs_content_references():
    """Linking a caption via gdrive sync must refresh the video's reference tracking."""
    website = WebsiteFactory.create()

    video = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        filename="lecture1_mp4",
        metadata={"resourcetype": "Video", "video_files": {}},
    )
    caption_en = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_vtt",
        file=f"courses/{website.name}/lecture1_captions.vtt",
    )

    assert caption_en not in video.referenced_by.all()

    _link_resource_to_video(caption_en, video, settings.YT_FIELD_CAPTIONS_RESOURCES)

    video.refresh_from_db()
    assert caption_en in video.referenced_by.all()


@pytest.mark.django_db
def test_link_video_caption_transcript_resources_syncs_content_references():
    """Auto-linking captions onto a newly-synced video resource must refresh reference tracking."""
    website = WebsiteFactory.create()

    caption_en = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_vtt",
        file=f"courses/{website.name}/lecture1_captions.vtt",
    )
    video = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        filename="lecture1_mp4",
        metadata={"resourcetype": "Video", "video_files": {}},
    )

    assert caption_en not in video.referenced_by.all()

    _link_video_caption_transcript_resources(video)

    video.refresh_from_db()
    assert caption_en in video.referenced_by.all()


def _extensionless_video(website):
    """Create a video resource whose filename has no extension, as in ESD.932"""
    return WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        filename="mitesd_932s06_lec03",
        metadata={
            "resourcetype": "Video",
            "video_metadata": {"youtube_id": "yt-lec3"},
            "video_files": {},
        },
    )


@pytest.mark.django_db
def test_link_caption_to_extensionless_video():
    """A Drive caption named after an extension-less video links to that video"""
    website = WebsiteFactory.create()
    video_resource = _extensionless_video(website)
    es_caption = WebsiteContentFactory.create(
        website=website,
        filename="mitesd_932s06_lec03_captions-es_vtt",
        file=f"{website.s3_path}/mitesd_932s06_lec03_captions-es.vtt",
    )

    _link_video_caption_transcript_resources(es_caption)

    video_resource.refresh_from_db()
    assert video_resource.metadata["video_files"]["video_captions_resources"][
        "content"
    ] == [str(es_caption.text_id)]


@pytest.mark.django_db
def test_misnamed_caption_links_to_no_video():
    """A caption named after a cut-down video name links to no video"""
    website = WebsiteFactory.create()
    video_resource = _extensionless_video(website)
    misnamed_caption = WebsiteContentFactory.create(
        website=website,
        filename="mitesd_932s06_captions_vtt",
        file=f"{website.s3_path}/mitesd_932s06_captions.vtt",
    )

    _link_video_caption_transcript_resources(misnamed_caption)

    video_resource.refresh_from_db()
    assert video_resource.metadata["video_files"] == {}


@pytest.mark.django_db
def test_drive_caption_with_language_before_keyword_links_to_video():
    """A Drive caption with the language before the keyword links to its video"""
    website = WebsiteFactory.create(
        starter=WebsiteStarterFactory.create(
            config=site_config_with_resource_languages("en", "es")
        )
    )
    video = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        filename="lecture-1_mp4",
        metadata={"resourcetype": RESOURCE_TYPE_VIDEO, "video_files": {}},
    )
    caption = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        filename="lecture-1_es_captions_vtt",
        file=f"{website.s3_path}/lecture-1_es_captions.vtt",
    )
    DriveFileFactory.create(
        website=website, resource=caption, name="Lecture-1_es_captions.vtt"
    )

    _link_video_caption_transcript_resources(caption)

    video.refresh_from_db()
    assert video.metadata["video_files"]["video_captions_resources"]["content"] == [
        str(caption.text_id)
    ]


@pytest.mark.django_db
def test_link_resource_to_video_appends_to_legacy_string_link():
    """A caption relation stored as a bare id string keeps that id and gets the new one"""
    website = WebsiteFactory.create()
    video = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        filename="lecture1_mp4",
        metadata={
            "resourcetype": "Video",
            "video_files": {
                "video_captions_resources": {
                    "content": "old-id",
                    "website": website.name,
                }
            },
        },
    )
    caption = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_vtt",
        file=f"courses/{website.name}/lecture1_captions.vtt",
    )

    _link_video_caption_transcript_resources(caption)

    video.refresh_from_db()
    assert video.metadata["video_files"]["video_captions_resources"]["content"] == [
        "old-id",
        str(caption.text_id),
    ]


def _drive_resource(website, name, sync_dt=None):
    """Create a completed Drive file with a resource for an uploaded file"""
    resource = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        file=f"{website.s3_path}/{name}",
        metadata={"resourcetype": RESOURCE_TYPE_OTHER},
    )
    DriveFileFactory.create(
        website=website,
        name=name,
        resource=resource,
        sync_dt=sync_dt,
        status=DriveFileStatus.COMPLETE,
    )
    return resource


@pytest.mark.django_db
def test_update_sync_status_warns_about_unmatched_caption_files():
    """A Drive caption file that no video links is listed, and the sync stays Complete"""
    now = now_in_utc()
    website = WebsiteFactory.create(
        synced_on=now, sync_status=WebsiteSyncStatus.PROCESSING, sync_errors=[]
    )
    _drive_resource(website, "orphan_captions-es.vtt", sync_dt=now)
    linked = _drive_resource(website, "lecture-1_captions.vtt", sync_dt=now)
    _drive_resource(website, "notes.pdf", sync_dt=now)
    create_video_resource(website, "lecture-1_mp4", captions=[str(linked.text_id)])

    update_sync_status(website, now)

    website.refresh_from_db()
    assert website.sync_status == WebsiteSyncStatus.COMPLETE
    assert website.sync_errors == [
        (
            "orphan_captions-es.vtt matches no video. Start the name with the "
            "video's file name, for example lecture-1_captions-es.vtt."
        )
    ]


@pytest.mark.django_db
def test_unlinked_caption_warnings_transcripts_and_names_without_keyword():
    """Transcripts get a PDF example, a .vtt with no keyword warns, links stop warnings"""
    website = WebsiteFactory.create()
    _drive_resource(website, "Lecture 2 Transcript.pdf")
    _drive_resource(website, "lecture-1.es.vtt")
    _drive_resource(website, "syllabus.pdf")
    legacy = _drive_resource(website, "lecture-3-captions.webvtt")
    transcript = _drive_resource(website, "lecture-3_transcript.pdf")
    create_video_resource(
        website, "lecture-3_mp4", transcripts=[str(transcript.text_id)]
    )
    create_video_resource(website, "lecture-4_mp4", captions=str(legacy.text_id))

    assert unlinked_caption_warnings(website) == [
        (
            "Lecture 2 Transcript.pdf matches no video. Start the name with the "
            "video's file name, for example lecture-1_transcript-es.pdf."
        ),
        (
            "lecture-1.es.vtt matches no video. Start the name with the video's "
            "file name, for example lecture-1_captions-es.vtt."
        ),
    ]


@pytest.mark.django_db
def test_update_sync_status_warnings_keep_error_status():
    """Warnings are added after the status is worked out, so errors still show"""
    now = now_in_utc()
    website = WebsiteFactory.create(
        synced_on=now, sync_status=WebsiteSyncStatus.PROCESSING, sync_errors=[]
    )
    _drive_resource(website, "orphan_captions.vtt", sync_dt=now)
    DriveFileFactory.create(
        website=website,
        sync_dt=now,
        status=DriveFileStatus.FAILED,
        sync_error="Could not create a resource from Google Drive file broken.pdf",
    )

    update_sync_status(website, now)

    website.refresh_from_db()
    assert website.sync_status == WebsiteSyncStatus.ERRORS
    assert website.sync_errors == [
        "Could not create a resource from Google Drive file broken.pdf",
        (
            "orphan_captions.vtt matches no video. Start the name with the video's "
            "file name, for example lecture-1_captions-es.vtt."
        ),
    ]
