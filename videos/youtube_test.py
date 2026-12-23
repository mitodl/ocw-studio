"""
Tests for youtube api
"""

import random
import string
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from googleapiclient.errors import HttpError

from content_sync.constants import VERSION_DRAFT, VERSION_LIVE
from main.feature_flags import FEATURE_FLAG_ENABLE_YOUTUBE_UPDATE
from users.factories import UserFactory
from videos.conftest import MockHttpErrorResponse
from videos.constants import (
    DESTINATION_YOUTUBE,
    YT_MAX_LENGTH_DESCRIPTION,
    YT_MAX_LENGTH_TITLE,
)
from videos.factories import VideoFactory, VideoFileFactory
from videos.messages import YouTubeUploadFailureMessage, YouTubeUploadSuccessMessage
from videos.utils import parse_tags
from videos.youtube import (
    CAPTION_UPLOAD_NAME,
    YouTubeApi,
    YouTubeUploadException,
    get_video_privacy_status,
    mail_youtube_upload_failure,
    mail_youtube_upload_success,
    strip_bad_chars,
    update_youtube_metadata,
)
from websites.constants import (
    CONTENT_TYPE_RESOURCE,
    RESOURCE_TYPE_IMAGE,
    RESOURCE_TYPE_VIDEO,
)
from websites.factories import WebsiteContentFactory, WebsiteFactory
from websites.models import WebsiteContent
from websites.utils import set_dict_field

pytestmark = pytest.mark.django_db

# pylint: disable=redefined-outer-name,unused-argument,no-value-for-parameter,unused-variable


@pytest.fixture
def youtube_mocker(mocker):
    """Return a mock YouTube api client"""
    return mocker.patch("videos.youtube.build")


@pytest.fixture
def youtube_website(mocker):
    """Return a website with YouTube resources"""
    website = WebsiteFactory.create()
    WebsiteContentFactory.create(
        type=CONTENT_TYPE_RESOURCE,
        metadata={
            "resourcetype": RESOURCE_TYPE_IMAGE,
            "video_metadata": {"youtube_id": "fakeid"},
        },
    )
    for youtube_id in ["", None, "abc123", "def456"]:
        WebsiteContentFactory.create(
            website=website,
            type=CONTENT_TYPE_RESOURCE,
            metadata={
                "resourcetype": RESOURCE_TYPE_VIDEO,
                "video_metadata": {"youtube_id": youtube_id},
            },
        )
    return website


@pytest.fixture
def mock_mail(mocker):
    """Objects and mocked functions for mail tests"""
    mock_get_message_sender = mocker.patch("videos.youtube.get_message_sender")
    mock_sender = mock_get_message_sender.return_value.__enter__.return_value
    video_file = VideoFileFactory.create()
    users = UserFactory.create_batch(4)
    for user in users[:2]:
        user.groups.add(video_file.video.website.admin_group)
    for user in users[2:]:
        user.groups.add(video_file.video.website.editor_group)
    return SimpleNamespace(
        mock_get_message_sender=mock_get_message_sender,
        mock_sender=mock_sender,
        video_file=video_file,
        users=users,
    )


def test_youtube_settings(mocker, settings):
    """
    Test that YouTube object creation uses YT_* settings for credentials
    """
    settings.YT_ACCESS_TOKEN = "yt_access_token"  # noqa: S105
    settings.YT_CLIENT_ID = "yt_client_id"
    settings.YT_CLIENT_SECRET = "yt_secret"  # noqa: S105
    settings.YT_REFRESH_TOKEN = "yt_refresh"  # noqa: S105
    mock_oauth = mocker.patch("videos.youtube.Credentials")
    YouTubeApi()
    mock_oauth.assert_called_with(
        settings.YT_ACCESS_TOKEN,
        client_id=settings.YT_CLIENT_ID,
        client_secret=settings.YT_CLIENT_SECRET,
        refresh_token=settings.YT_REFRESH_TOKEN,
        token_uri="https://accounts.google.com/o/oauth2/token",  # noqa: S106
    )


def test_upload_video(youtube_mocker):
    """
    Test that the upload_video task calls the YouTube API execute method
    """
    videofile = VideoFileFactory()
    youtube_id = "M6LymW_8qVk"
    video_upload_response = {
        "id": youtube_id,
        "kind": "youtube#video",
        "snippet": {"description": "Testing description", "title": "Testing123"},
        "status": {"uploadStatus": "uploaded"},
    }
    youtube_mocker().videos.return_value.insert.return_value.next_chunk.side_effect = [
        (None, None),
        (None, video_upload_response),
    ]
    response, _ = YouTubeApi().upload_video(videofile)
    assert response == video_upload_response


def test_upload_video_no_id(youtube_mocker):
    """
    Test that the upload_video task fails if the response contains no id
    """
    videofile = VideoFileFactory()
    youtube_mocker().videos.return_value.insert.return_value.next_chunk.return_value = (
        None,
        {},
    )
    with pytest.raises(YouTubeUploadException):
        YouTubeApi().upload_video(videofile)


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        [HttpError(MockHttpErrorResponse(500), b""), True],  # noqa: PT007
        [HttpError(MockHttpErrorResponse(403), b""), False],  # noqa: PT007
        [OSError, True],  # noqa: PT007
        [IndexError, False],  # noqa: PT007
    ],
)
def test_upload_errors_retryable(mocker, youtube_mocker, error, retryable):
    """
    Test that uploads are retried 10x for retryable exceptions
    """
    mocker.patch("videos.youtube.time")
    videofile = VideoFileFactory()
    youtube_mocker().videos.return_value.insert.return_value.next_chunk.side_effect = (
        error
    )
    with pytest.raises(Exception) as exc:  # noqa: PT011
        YouTubeApi().upload_video(videofile)
    assert str(exc.value).startswith("Retried YouTube upload 10x") == retryable


def test_upload_video_long_fields(mocker, youtube_mocker):
    """
    Test that the upload_youtube_video task truncates title and description if too long
    and sends no tags when the resource has none
    """
    name = "".join(random.choice(string.ascii_lowercase) for c in range(105))  # noqa: S311
    video_file = VideoFileFactory.create()
    video_file.video.source_key = video_file.s3_key.replace("file_", name)
    mocker.patch("videos.youtube.resumable_upload")
    mock_upload = youtube_mocker().videos.return_value.insert
    _response, merged_tags = YouTubeApi().upload_video(video_file)
    _called_args, called_kwargs = mock_upload.call_args
    assert called_kwargs["body"]["snippet"]["title"] == f"{name[:97]}..."
    assert "tags" not in called_kwargs["body"]["snippet"]
    assert merged_tags is None


@pytest.mark.parametrize("notify", [True, False])
def test_upload_notify_subscribers(mocker, youtube_mocker, notify):
    """
    Test that the upload_youtube_video task appropriately sets notifySubscribers
    """
    name = "".join(random.choice(string.ascii_lowercase) for c in range(50))  # noqa: S311
    video_file = VideoFileFactory.create()
    video_file.video.source_key = video_file.s3_key.replace("file_", name)
    mocker.patch("videos.youtube.resumable_upload")
    mock_upload = youtube_mocker().videos.return_value.insert
    YouTubeApi().upload_video(video_file, notify_subscribers=notify)
    _called_args, called_kwargs = mock_upload.call_args
    assert called_kwargs["notifySubscribers"] is notify


def test_upload_video_does_not_add_course_tag(mocker, youtube_mocker):
    """
    Test that upload_video sends only the resource's own tags, without the course slug.
    """
    website = WebsiteFactory.create(url_path="courses/test-course-fall-2020")
    video_file = VideoFileFactory.create(video__website=website)

    mocker.patch("videos.youtube.resumable_upload")
    mock_upload = youtube_mocker().videos.return_value.insert

    _response, merged_tags = YouTubeApi().upload_video(
        video_file, existing_tags="Python, Django"
    )

    _, called_kwargs = mock_upload.call_args
    assert called_kwargs["body"]["snippet"]["tags"] == ["django", "python"]
    assert merged_tags == "django, python"


def test_upload_video_handles_duplicate_tags_in_existing(mocker, youtube_mocker):
    """
    Test that upload_video handles duplicate tags within existing_tags properly.
    """
    video_file = VideoFileFactory.create()

    # existing_tags has duplicate tags in different cases and with whitespace
    existing_tags = "Python, django, PYTHON,  AI  , Django"

    mocker.patch("videos.youtube.resumable_upload")
    mock_upload = youtube_mocker().videos.return_value.insert

    YouTubeApi().upload_video(video_file, existing_tags=existing_tags)

    _, called_kwargs = mock_upload.call_args

    # Duplicates are removed (case-insensitive) and tags are sorted
    assert called_kwargs["body"]["snippet"]["tags"] == ["ai", "django", "python"]


def test_upload_video_normalizes_all_tags(mocker, youtube_mocker):
    """
    Test that upload_video normalizes all tags (lowercase, strip whitespace).
    """
    video_file = VideoFileFactory.create()

    # existing_tags with mixed case and whitespace
    existing_tags = "  Machine Learning  , Deep-LEARNING, AI  "

    mocker.patch("videos.youtube.resumable_upload")
    mock_upload = youtube_mocker().videos.return_value.insert

    YouTubeApi().upload_video(video_file, existing_tags=existing_tags)

    _, called_kwargs = mock_upload.call_args

    tag_list = called_kwargs["body"]["snippet"]["tags"]

    # All tags should be lowercase and sorted
    assert tag_list == sorted(["machine learning", "deep-learning", "ai"])


@pytest.mark.parametrize("privacy", [None, "public"])
def test_update_video(settings, mocker, youtube_mocker, privacy):
    """update_video should send the correct data in a request to update YouTube metadata"""
    speakers = "speaker1, speaker2"
    tags = "tag1, tag2"
    youtube_id = "test video description"
    title = "TitleLngt>"
    description = "DescLngth>"
    content = WebsiteContentFactory.create(
        title=" ".join([title for i in range(11)]),
        metadata={
            "resourcetype": RESOURCE_TYPE_VIDEO,
            "video_metadata": {
                "youtube_description": " ".join([description for _ in range(501)]),
                "youtube_id": youtube_id,
                "video_tags": tags,
                "video_speakers": speakers,
            },
        },
    )

    expected_title = f"{' '.join([title.replace('>', '') for _ in range(9)])}..."
    expected_desc = f"{' '.join([description.replace('>', '') for _ in range(499)])}..."
    expected_tags = parse_tags(tags)

    assert len(content.title) > YT_MAX_LENGTH_TITLE
    assert (
        len(content.metadata["video_metadata"]["youtube_description"])
        > YT_MAX_LENGTH_DESCRIPTION
    )
    assert len(expected_title) <= YT_MAX_LENGTH_TITLE
    assert len(expected_desc) <= YT_MAX_LENGTH_DESCRIPTION

    mock_update_caption = mocker.patch("videos.youtube.YouTubeApi.update_captions")

    YouTubeApi().update_video(content, privacy=privacy)
    youtube_mocker().videos.return_value.update.assert_any_call(
        part="snippet",
        body={
            "id": youtube_id,
            "snippet": {
                "title": expected_title,
                "description": expected_desc,
                "tags": expected_tags,
                "categoryId": settings.YT_CATEGORY_ID,
            },
        },
    )
    if privacy is not None:
        youtube_mocker().videos.return_value.update.assert_any_call(
            part="status",
            body={
                "id": youtube_id,
                "status": {"privacyStatus": privacy, "embeddable": True},
            },
        )

    mock_update_caption.assert_called_once_with(content, youtube_id)


@pytest.mark.parametrize(
    ("studio_tags", "expected_tags"),
    [
        ("Python, Django", ["django", "python"]),
        ("", []),
    ],
)
def test_update_video_does_not_add_course_tag(
    settings, mocker, youtube_mocker, studio_tags, expected_tags
):
    """
    update_video should send only the tags set in Studio, so a course tag removed
    in Studio stays removed after publish.
    """
    youtube_id = "test_video_no_course_tag"
    content = WebsiteContentFactory.create(
        website__url_path="courses/test-course-fall-2020",
        metadata={
            "resourcetype": RESOURCE_TYPE_VIDEO,
            "video_metadata": {
                "youtube_description": "Test video description",
                "youtube_id": youtube_id,
                "video_tags": studio_tags,
            },
        },
    )

    mocker.patch("videos.youtube.YouTubeApi.update_captions")

    YouTubeApi().update_video(content)

    calls = youtube_mocker().videos.return_value.update.call_args_list
    snippet_call = next(call for call in calls if call[1]["part"] == "snippet")
    assert snippet_call[1]["body"]["snippet"]["tags"] == expected_tags

    content.refresh_from_db()
    assert content.metadata["video_metadata"]["video_tags"] == ", ".join(expected_tags)


def test_video_status(youtube_mocker):
    """
    Test that the 'video_status' method returns the correct value from the API response
    """
    expected_status = "processed"
    youtube_mocker().videos.return_value.list.return_value.execute.return_value = {
        "etag": '"ld9biNPKjAjgjV7EZ4EKeEGrhao/Lf7oS5V-Gjw0XHBBKFJRpn60z3w"',
        "items": [
            {
                "etag": '"ld9biNPKjAjgjV7EZ4EKeEGrhao/-UL82wRXbq3YJiMZuZpqCWKoq6Q"',
                "id": "wAjoqsZng_M",
                "kind": "youtube#video",
                "status": {
                    "embeddable": True,
                    "license": "youtube",
                    "privacyStatus": "unlisted",
                    "publicStatsViewable": True,
                    "uploadStatus": expected_status,
                },
            }
        ],
        "kind": "youtube#videoListResponse",
        "pageInfo": {"resultsPerPage": 1, "totalResults": 1},
    }
    assert YouTubeApi().video_status("foo") == expected_status
    youtube_mocker().videos.return_value.list.assert_called_once_with(
        id="foo", part="status"
    )


def test_strip_bad_chars():
    """
    Test that `<`,`>` characters are removed from text
    """
    assert strip_bad_chars("<OV>S>") == "OVS"


def test_mail_youtube_upload_failure(settings, mock_mail):
    """Test that the appropriate mail functions are called with correct args"""
    mail_youtube_upload_failure(mock_mail.video_file)
    mock_mail.mock_get_message_sender.assert_called_once_with(
        YouTubeUploadFailureMessage
    )
    assert (
        mock_mail.mock_sender.build_and_send_message.call_count
        == len(mock_mail.users) + 1
    )
    website = mock_mail.video_file.video.website
    for collaborator in website.collaborators:
        mock_mail.mock_sender.build_and_send_message.assert_any_call(
            collaborator,
            {
                "site": {
                    "title": website.title,
                    "url": f"{settings.SITE_BASE_URL}sites/{website.name}",
                },
                "video": {
                    "filename": mock_mail.video_file.video.source_key.split("/")[-1]
                },
            },
        )


def test_mail_youtube_upload_success(settings, mock_mail):
    """Test that the appropriate mail functions are called with correct args"""
    mail_youtube_upload_success(mock_mail.video_file)
    mock_mail.mock_get_message_sender.assert_called_once_with(
        YouTubeUploadSuccessMessage
    )
    assert (
        mock_mail.mock_sender.build_and_send_message.call_count
        == len(mock_mail.users) + 1
    )
    website = mock_mail.video_file.video.website
    for collaborator in website.collaborators:
        mock_mail.mock_sender.build_and_send_message.assert_any_call(
            collaborator,
            {
                "site": {
                    "title": website.title,
                    "url": f"{settings.SITE_BASE_URL}sites/{website.name}",
                },
                "video": {
                    "filename": mock_mail.video_file.video.source_key.split("/")[-1],
                    "url": f"https://www.youtube.com/watch?v={mock_mail.video_file.destination_id}",
                },
            },
        )


def test_mail_youtube_upload_failure_exception_handling(mocker, mock_mail):
    """Test that exceptions in mail_youtube_upload_failure are handled gracefully"""
    mock_log = mocker.patch("videos.youtube.log.exception")
    # Mock get_message_sender to raise an exception
    mock_mail.mock_get_message_sender.side_effect = Exception("Email service error")

    # This should not raise an exception
    mail_youtube_upload_failure(mock_mail.video_file)

    # Verify the exception was logged
    mock_log.assert_called_once_with(
        "Failed to send YouTube upload failure notification"
    )


def test_mail_youtube_upload_failure_collaborators_exception(mocker, mock_mail):
    """Test exception handling when iterating over collaborators fails"""
    mock_log = mocker.patch("videos.youtube.log.exception")

    # Save the original collaborators property to restore later
    website_collaboratores_original = type(
        mock_mail.video_file.video.website
    ).collaborators

    # Mock the website.collaborators property to raise an exception
    mock_collaborators = mocker.PropertyMock(
        side_effect=Exception("Collaborators access error")
    )
    type(mock_mail.video_file.video.website).collaborators = mock_collaborators

    # This should not raise an exception
    mail_youtube_upload_failure(mock_mail.video_file)

    # Verify the exception was logged
    mock_log.assert_called_once_with(
        "Failed to send YouTube upload failure notification"
    )

    # Clean up by restoring the original property
    type(
        mock_mail.video_file.video.website
    ).collaborators = website_collaboratores_original


def test_mail_youtube_upload_success_exception_handling(mocker, mock_mail):
    """Test that exceptions in mail_youtube_upload_success are handled gracefully"""
    mock_log = mocker.patch("videos.youtube.log.exception")
    # Mock get_message_sender to raise an exception
    mock_mail.mock_get_message_sender.side_effect = Exception("Email service error")

    # This should not raise an exception
    mail_youtube_upload_success(mock_mail.video_file)

    # Verify the exception was logged
    mock_log.assert_called_once_with(
        "Failed to send YouTube upload success notification"
    )


def test_mail_youtube_upload_success_collaborators_exception(mocker, mock_mail):
    """Test exception handling when iterating over collaborators fails"""
    mock_log = mocker.patch("videos.youtube.log.exception")

    # Save the original collaborators property to restore later
    website_collaboratores_original = type(
        mock_mail.video_file.video.website
    ).collaborators

    # Mock the website.collaborators property to raise an exception
    mock_collaborators = mocker.PropertyMock(
        side_effect=Exception("Collaborators access error")
    )
    type(mock_mail.video_file.video.website).collaborators = mock_collaborators

    # This should not raise an exception
    mail_youtube_upload_success(mock_mail.video_file)

    # Verify the exception was logged
    mock_log.assert_called_once_with(
        "Failed to send YouTube upload success notification"
    )

    # Clean up by restoring the original property
    type(
        mock_mail.video_file.video.website
    ).collaborators = website_collaboratores_original


def test_mail_youtube_upload_success_sender_exception(mocker, mock_mail):
    """Test exception handling when sender.build_and_send_message fails"""
    mock_log = mocker.patch("videos.youtube.log.exception")
    # Mock sender.build_and_send_message to raise an exception
    mock_mail.mock_sender.build_and_send_message.side_effect = Exception(
        "Send message error"
    )

    # This should not raise an exception
    mail_youtube_upload_success(mock_mail.video_file)

    # Verify the exception was logged
    mock_log.assert_called_once_with(
        "Failed to send YouTube upload success notification"
    )


def test_mail_youtube_upload_failure_sender_exception(mocker, mock_mail):
    """Test exception handling when sender.build_and_send_message fails"""
    mock_log = mocker.patch("videos.youtube.log.exception")
    # Mock sender.build_and_send_message to raise an exception
    mock_mail.mock_sender.build_and_send_message.side_effect = Exception(
        "Send message error"
    )

    # This should not raise an exception
    mail_youtube_upload_failure(mock_mail.video_file)

    # Verify the exception was logged
    mock_log.assert_called_once_with(
        "Failed to send YouTube upload failure notification"
    )


@pytest.mark.parametrize(
    ("version", "is_draft", "previously_published", "expected_privacy"),
    [
        (VERSION_LIVE, False, True, "public"),
        (VERSION_LIVE, False, False, "public"),
        (VERSION_LIVE, True, True, "unlisted"),
        (VERSION_LIVE, True, False, "unlisted"),
        (VERSION_DRAFT, False, True, None),
        (VERSION_DRAFT, False, False, "unlisted"),
        (VERSION_DRAFT, True, True, "unlisted"),
        (VERSION_DRAFT, True, False, "unlisted"),
    ],
)
def test_get_video_privacy_status(
    version, is_draft, previously_published, expected_privacy
):
    """Only a live publish of non-draft videos should make them public"""
    assert (
        get_video_privacy_status(
            version=version,
            is_draft=is_draft,
            previously_published=previously_published,
        )
        == expected_privacy
    )


@pytest.mark.parametrize("res_draft", [True, False])
@pytest.mark.parametrize("video_file_exists", [True, False])
@pytest.mark.parametrize("youtube_enabled", [True, False])
@pytest.mark.parametrize("is_ocw", [True, False])
@pytest.mark.parametrize("previously_published", [True, False])
@pytest.mark.parametrize("version", [VERSION_DRAFT, VERSION_LIVE])
def test_update_youtube_metadata(  # pylint:disable=too-many-arguments  # noqa: PLR0913, PLR0917
    mocker,
    settings,
    youtube_website,
    video_file_exists,
    youtube_enabled,
    is_ocw,
    version,
    res_draft,
    previously_published,
):
    """Check that youtube.update_video is called for appropriate resources and not others"""
    mock_youtube = mocker.patch("videos.youtube.YouTubeApi")
    mock_update_video = mock_youtube.return_value.update_video
    mocker.patch("videos.youtube.is_ocw_site", return_value=is_ocw)
    mocker.patch("videos.youtube.is_youtube_enabled", return_value=youtube_enabled)
    mocker.patch(
        "videos.youtube.is_feature_enabled", return_value=True
    )  # Enable updates
    youtube_website.publish_date = timezone.now() if previously_published else None
    youtube_website.unpublish_status = None
    youtube_website.save()

    for youtube_id in ["", None, "abc123", "def456"]:
        if video_file_exists:
            VideoFileFactory.create(
                video=VideoFactory.create(website=youtube_website),
                destination=DESTINATION_YOUTUBE,
                destination_id=youtube_id,
            )
            content = WebsiteContent.objects.get(
                website=youtube_website,
                metadata__video_metadata__youtube_id=youtube_id,
            )
            set_dict_field(content.metadata, "draft", res_draft)
            content.save()
    update_youtube_metadata(youtube_website, version=version)
    if youtube_enabled and is_ocw:
        mock_youtube.assert_called_once()
        # Don't update metadata for imported ocw course videos except on production
        if video_file_exists:
            assert mock_update_video.call_count == 2
            for youtube_id in ["abc123", "def456"]:
                final_privacy = get_video_privacy_status(
                    version=version,
                    is_draft=res_draft,
                    previously_published=previously_published,
                )

                mock_update_video.assert_any_call(
                    WebsiteContent.objects.get(
                        website=youtube_website,
                        metadata__video_metadata__youtube_id=youtube_id,
                    ),
                    privacy=final_privacy,
                )
        else:
            mock_update_video.assert_not_called()
    else:
        mock_update_video.assert_not_called()


def test_update_youtube_metadata_error(mocker, youtube_website):
    """Log any error and move on"""
    mock_log = mocker.patch("videos.youtube.log.exception")
    mock_youtube = mocker.patch("videos.youtube.YouTubeApi")
    mock_youtube.return_value.update_video = mocker.Mock(
        side_effect=Exception("generic exception")
    )
    mocker.patch("videos.youtube.is_ocw_site", return_value=True)
    mocker.patch("videos.youtube.is_youtube_enabled", return_value=True)
    mocker.patch(
        "videos.youtube.is_feature_enabled", return_value=True
    )  # Enable updates
    VideoFileFactory.create(
        video=VideoFactory.create(website=youtube_website),
        destination=DESTINATION_YOUTUBE,
        destination_id="abc123",
    )
    update_youtube_metadata(youtube_website, version=VERSION_DRAFT)
    mock_log.assert_any_call(
        "Unexpected error updating metadata for video resource %d", mocker.ANY
    )


def test_update_youtube_metadata_blocked_by_default(settings, mocker, youtube_website):
    """Test that YouTube metadata updates are blocked by default when feature flag is not enabled"""
    settings.YT_TEST_VIDEO_IDS = []  # No test videos configured
    mock_log = mocker.patch("videos.youtube.log.info")
    mock_youtube = mocker.patch("videos.youtube.YouTubeApi")
    mock_update_video = mock_youtube.return_value.update_video
    mocker.patch("videos.youtube.is_ocw_site", return_value=True)
    mocker.patch("videos.youtube.is_youtube_enabled", return_value=True)
    mock_feature_flag = mocker.patch(
        "videos.youtube.is_feature_enabled", return_value=False
    )

    # Create video files for the youtube_website fixture's videos
    for youtube_id in ["abc123", "def456"]:
        VideoFileFactory.create(
            video=VideoFactory.create(website=youtube_website),
            destination=DESTINATION_YOUTUBE,
            destination_id=youtube_id,
        )

    update_youtube_metadata(youtube_website, version=VERSION_DRAFT)

    # Verify that the feature flag was checked with the correct constant
    mock_feature_flag.assert_called_with(FEATURE_FLAG_ENABLE_YOUTUBE_UPDATE)
    # Verify that metadata updates were skipped for both videos
    assert mock_log.call_count == 2
    mock_log.assert_any_call(
        "Skipping YouTube metadata update for video %s (feature flag not enabled)",
        "abc123",
    )
    mock_log.assert_any_call(
        "Skipping YouTube metadata update for video %s (feature flag not enabled)",
        "def456",
    )
    mock_update_video.assert_not_called()


@pytest.mark.parametrize(
    ("test_video_ids", "youtube_id", "feature_flag_enabled", "should_update"),
    [
        # Feature flag disabled (default) - all videos blocked
        ([], "test123", False, False),  # Empty test list, flag off = skip all
        (
            ["test123"],
            "test123",
            False,
            True,
        ),  # In test list, flag off = update (bypass)
        (
            ["test123"],
            "other456",
            False,
            False,
        ),  # Not in test list, flag off = skip
        # Feature flag enabled scenarios
        (
            [],
            "test123",
            True,
            True,
        ),  # Empty test list, flag on = update all
        (
            ["test123"],
            "test123",
            True,
            True,
        ),  # In test list, flag on = update
        (
            ["test123"],
            "other456",
            True,
            True,
        ),  # Not in test list, flag on = update
        (
            ["vid1", "vid2"],
            "vid2",
            True,
            True,
        ),  # In test list, flag on = update
        (
            ["vid1", "vid2"],
            "vid3",
            True,
            True,
        ),  # Not in test list, flag on = update
    ],
)
def test_update_youtube_metadata_with_test_video_ids(  # noqa: PLR0913
    settings, mocker, test_video_ids, youtube_id, feature_flag_enabled, should_update
):
    """Test that YT_TEST_VIDEO_IDS always bypasses the feature flag for listed videos"""
    settings.YT_TEST_VIDEO_IDS = test_video_ids
    mock_log = mocker.patch("videos.youtube.log")
    mock_youtube = mocker.patch("videos.youtube.YouTubeApi")
    mock_update_video = mock_youtube.return_value.update_video
    mocker.patch("videos.youtube.is_ocw_site", return_value=True)
    mocker.patch("videos.youtube.is_youtube_enabled", return_value=True)
    mocker.patch("videos.youtube.is_feature_enabled", return_value=feature_flag_enabled)

    website = WebsiteFactory.create(
        publish_date=timezone.now() - timezone.timedelta(hours=1),
        unpublish_status=None,
    )
    video_resource = WebsiteContentFactory.create(
        website=website,
        type=CONTENT_TYPE_RESOURCE,
        metadata={
            "resourcetype": RESOURCE_TYPE_VIDEO,
            "video_metadata": {"youtube_id": youtube_id},
        },
    )

    VideoFileFactory.create(
        video=VideoFactory.create(website=website),
        destination=DESTINATION_YOUTUBE,
        destination_id=youtube_id,
    )

    update_youtube_metadata(website, version=VERSION_DRAFT)

    if should_update:
        mock_update_video.assert_called_once()
        # Verify it was called with the correct video resource
        call_args = mock_update_video.call_args
        assert call_args[0][0].id == video_resource.id
    else:
        mock_update_video.assert_not_called()
        # Verify the skip message was logged
        mock_log.info.assert_called_once_with(
            "Skipping YouTube metadata update for video %s (feature flag not enabled)",
            youtube_id,
        )


def test_update_youtube_metadata_no_videos(mocker):
    """Youtube API should not be instantiated if there are no videos"""
    mocker.patch("videos.youtube.is_ocw_site", return_value=True)
    mocker.patch("videos.youtube.is_youtube_enabled", return_value=True)
    mock_youtube = mocker.patch("videos.youtube.YouTubeApi")
    update_youtube_metadata(WebsiteFactory.create())
    mock_youtube.assert_not_called()


@pytest.mark.parametrize("existing_captions", [True, False])
def test_update_captions(settings, mocker, youtube_mocker, existing_captions):
    """
    Test update_captions
    """
    youtube_id = "abc123"
    captions = b"these are the file contents!"

    videofile = VideoFileFactory.create(
        destination=DESTINATION_YOUTUBE, destination_id=youtube_id
    )
    video = videofile.video

    video.webvtt_transcript_file = SimpleUploadedFile("file.txt", captions)
    video.save()

    content = WebsiteContentFactory.create(
        metadata={
            "resourcetype": RESOURCE_TYPE_VIDEO,
            "video_metadata": {
                "youtube_id": youtube_id,
            },
        },
        website=video.website,
    )

    if existing_captions:
        existing_captions_response = {
            "items": [
                {"id": "youtube_caption_id", "snippet": {"name": CAPTION_UPLOAD_NAME}}
            ]
        }
    else:
        existing_captions_response = {"items": []}

    mock_media_upload = mocker.patch("videos.youtube.MediaIoBaseUpload")
    mock_bytes_io = mocker.patch("videos.youtube.BytesIO")

    youtube_mocker().captions.return_value.list.return_value.execute.return_value = (
        existing_captions_response
    )

    YouTubeApi().update_captions(content, youtube_id)
    youtube_mocker().captions.return_value.list.assert_any_call(
        part="snippet", videoId=youtube_id
    )

    mock_bytes_io.assert_called_once_with(captions)

    mock_media_upload.assert_called_once_with(
        mock_bytes_io.return_value, mimetype="text/vtt", chunksize=-1, resumable=True
    )

    if existing_captions:
        youtube_mocker().captions.return_value.update.assert_any_call(
            part="snippet",
            body={"id": "youtube_caption_id"},
            media_body=mock_media_upload.return_value,
        )
    else:
        youtube_mocker().captions.return_value.insert.assert_any_call(
            part="snippet",
            sync=False,
            body={
                "snippet": {
                    "language": "en",
                    "name": CAPTION_UPLOAD_NAME,
                    "videoId": youtube_id,
                }
            },
            media_body=mock_media_upload.return_value,
        )


@pytest.mark.parametrize(
    ("existing_name", "expected_method"),
    [
        ("", "insert"),
        ("ocw_captions_upload", "insert"),
        ("CC (English)", "update"),
    ],
)
def test_update_captions_name(mocker, youtube_mocker, existing_name, expected_method):
    """Verify that the caption name used is CC (English)"""
    mock_captions = youtube_mocker().captions
    mock_captions().list().execute.return_value = {
        "items": [{"id": "test_id", "snippet": {"name": existing_name}}]
        if existing_name
        else []
    }

    website = WebsiteFactory.create()
    resource = WebsiteContentFactory.create(website=website)

    video_file = VideoFileFactory.create(
        destination=DESTINATION_YOUTUBE,
        destination_id="dummy_video_id",
        video__website=website,
    )

    video_file.video.webvtt_transcript_file = SimpleUploadedFile(
        "dummy.vtt", b"some vtt", content_type="text/vtt"
    )
    video_file.video.save()

    YouTubeApi().update_captions(resource, "dummy_video_id")

    if expected_method == "insert":
        mock_captions().insert.assert_called_once()
        mock_captions().update.assert_not_called()
        assert (
            mock_captions().insert.call_args[1]["body"]["snippet"]["name"]
            == "CC (English)"
        )
    else:
        mock_captions().update.assert_called_once()
        mock_captions().insert.assert_not_called()
