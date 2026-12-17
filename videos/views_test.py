"""Tests for videos.views"""

import hashlib
import json
from base64 import urlsafe_b64encode
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from django.http.response import HttpResponse
from django.urls import reverse
from rest_framework.status import HTTP_400_BAD_REQUEST

from gdrive_sync.factories import DriveFileFactory
from users.factories import UserFactory
from videos.conftest import TEST_VIDEOS_WEBHOOK_PATH
from videos.constants import DESTINATION_YOUTUBE, VideoJobStatus, VideoStatus
from videos.factories import VideoFactory, VideoJobFactory
from websites.factories import WebsiteFactory

# pylint:disable=redefined-outer-name
pytestmark = pytest.mark.django_db


@pytest.fixture
def video_group(settings):
    """Collection of model objects for testing video views"""  # noqa: D401
    drive_file_id = "abc123"
    drive_file_name = "testvid.avi"
    website = WebsiteFactory.create()
    video = VideoFactory.create(
        source_key=f"{settings.DRIVE_S3_UPLOAD_PREFIX}/{website.short_id}/{drive_file_id}/{drive_file_name}",
        status=VideoStatus.TRANSCODING,
    )
    video_job = VideoJobFactory.create(
        video=video,
    )
    drive_file = DriveFileFactory.create(
        file_id=drive_file_id,
        name=drive_file_name,
        video=video,
        s3_key=video.source_key,
    )
    return SimpleNamespace(video=video, video_job=video_job, drive_file=drive_file)


def test_transcode_jobs_success(settings, mocker, drf_client, video_group):
    """TranscodeJobView should process MediaConvert success notification appropriately"""
    # prepare_video_download_file moves the download file in S3 (tested in
    # videos/api_test.py). Unmocked, boto retries the unreachable dev Minio
    # address for minutes before update_video_job swallows the error.
    mock_prepare_download = mocker.patch("videos.api.prepare_video_download_file")
    video = video_group.video
    video_job = video_group.video_job
    with open(  # noqa: PTH123
        f"{TEST_VIDEOS_WEBHOOK_PATH}/cloudwatch_sns_complete.json",
        encoding="utf-8",
    ) as infile:
        data = json.loads(
            infile.read()
            .replace("AWS_ACCOUNT_ID", settings.AWS_ACCOUNT_ID)
            .replace("AWS_REGION", settings.AWS_REGION)
            .replace("AWS_BUCKET", settings.AWS_STORAGE_BUCKET_NAME)
            .replace("VIDEO_JOB_ID", video_job.job_id)
            .replace("TRANSCODE_PREFIX", settings.VIDEO_S3_TRANSCODE_PREFIX)
            .replace("SHORT_ID", video.website.short_id)
            .replace("DRIVE_FILE_ID", video_group.drive_file.file_id)
        )
    response = drf_client.post(reverse("transcode_jobs"), data=data)
    assert response.status_code == 200
    video.refresh_from_db()
    video_job.refresh_from_db()
    assert video.videofiles.count() == 3
    assert video.videofiles.filter(destination=DESTINATION_YOUTUBE).count() == 1
    assert video_job.status == VideoJobStatus.COMPLETE
    mock_prepare_download.assert_called_once_with(video)


def test_transcode_jobs_failure(settings, drf_client, video_group):
    """TranscodeJobView should process MediaConvert failure notification appropriately"""
    video = video_group.video
    video_job = video_group.video_job
    with open(  # noqa: PTH123
        f"{TEST_VIDEOS_WEBHOOK_PATH}/cloudwatch_sns_error.json", encoding="utf-8"
    ) as infile:
        data = json.loads(
            infile.read()
            .replace("AWS_ACCOUNT_ID", settings.AWS_ACCOUNT_ID)
            .replace("AWS_REGION", settings.AWS_REGION)
            .replace("VIDEO_JOB_ID", video_job.job_id)
        )
    response = drf_client.post(reverse("transcode_jobs"), data=data)
    assert response.status_code == 200
    video.refresh_from_db()
    video_job.refresh_from_db()
    assert video.videofiles.count() == 0
    assert video.status == VideoStatus.FAILED
    assert video_job.status == VideoJobStatus.FAILED


def test_transcode_jobs_wrong_account(drf_client):
    """TranscodeJobView should raise a PermissionDenied if the AWS account id does not match"""
    with open(  # noqa: PTH123
        f"{TEST_VIDEOS_WEBHOOK_PATH}/cloudwatch_sns_complete.json",
        encoding="utf-8",
    ) as infile:
        data = json.loads(infile.read().replace("AWS_ACCOUNT_ID", "other_account_id"))
    response = drf_client.post(reverse("transcode_jobs"), data=data)
    assert response.status_code == 403


def test_transcode_jobs_subscribe(settings, mocker, drf_client):
    """TranscodeJobView should confirm a subscription request"""
    mock_get = mocker.patch("mitol.transcoding.views.requests.get")
    with open(  # noqa: PTH123
        f"{TEST_VIDEOS_WEBHOOK_PATH}/subscribe.json", encoding="utf-8"
    ) as infile:
        data = json.loads(
            infile.read()
            .replace("AWS_ACCOUNT_ID", settings.AWS_ACCOUNT_ID)
            .replace("AWS_REGION", settings.AWS_REGION)
        )
    response = drf_client.post(reverse("transcode_jobs"), data=data)
    assert response.status_code == 200
    mock_get.assert_called_once_with(data["SubscribeURL"], timeout=60)


def test_transcode_jobs_subscribe_denied(settings, mocker, drf_client):
    """TranscodeJobView should deny a subscription request if the account id is wrong"""
    mock_get = mocker.patch("mitol.transcoding.views.requests.get")
    with open(  # noqa: PTH123
        f"{TEST_VIDEOS_WEBHOOK_PATH}/subscribe.json", encoding="utf-8"
    ) as infile:
        data = json.loads(
            infile.read()
            .replace("AWS_ACCOUNT_ID", "other_account")
            .replace("AWS_REGION", settings.AWS_REGION)
        )
    response = drf_client.post(reverse("transcode_jobs"), data=data)
    assert response.status_code == 403
    mock_get.assert_not_called()


def test_transcode_jobs_subscribe_bad_request(settings, mocker, drf_client):
    """TranscodeJobView should deny a subscription request if token is invalid"""
    mock_get = mocker.patch("mitol.transcoding.views.requests.get")
    with Path(f"{TEST_VIDEOS_WEBHOOK_PATH}/subscribe.json").open(
        encoding="utf-8"
    ) as infile:
        data = json.loads(
            infile.read()
            .replace("AWS_ACCOUNT_ID", settings.AWS_ACCOUNT_ID)
            .replace("AWS_REGION", settings.AWS_REGION)
        )

    # mock token
    data["Token"] = ""

    response = drf_client.post(reverse("transcode_jobs"), data=data)
    assert response.status_code == HTTP_400_BAD_REQUEST
    mock_get.assert_not_called()


@pytest.mark.parametrize("callback_key", [None, "callback_key", "different_key"])
@pytest.mark.parametrize("video_status", ["submitted_for_transcription", "complete"])
def test_transcript_job(mocker, video_status, callback_key, drf_client, settings):
    """TranscriptJobView should confirm a request and start update_transcripts_for_video job"""
    settings.THREEPLAY_CALLBACK_KEY = "callback_key"

    video = VideoFactory.create(status=video_status)
    update_transcripts_for_video_call = mocker.patch(
        "videos.views.update_transcripts_for_video.delay"
    )

    if callback_key:
        response = drf_client.post(
            reverse("transcript_jobs")
            + "?video_id="
            + str(video.id)
            + "&callback_key="
            + callback_key
        )
    else:
        response = drf_client.post(
            reverse("transcript_jobs") + "?video_id=" + str(video.id)
        )

    assert response.status_code == 200

    if video_status == "submitted_for_transcription" and (
        callback_key == "callback_key"
    ):
        update_transcripts_for_video_call.assert_called_once_with(video.id)
    else:
        update_transcripts_for_video_call.assert_not_called()


def test_youtube_token_initial_get(mocker, admin_client):
    """User should be redirected to an authentication url"""
    mock_redirect = mocker.patch("videos.views.redirect", return_value=HttpResponse())
    mocker.patch("rest_framework.views.isinstance", return_value=True)
    admin_client.get(reverse("yt_tokens"), follow=True)
    mock_redirect.assert_called_once()


# google-auth-oauthlib sets the token expiry with datetime.utcfromtimestamp()
@pytest.mark.filterwarnings("ignore:datetime.datetime.utcfromtimestamp")
def test_youtube_token_callback(mocker, admin_client):
    """The callback should redeem the code with the verifier from the first request"""
    token_request = mocker.patch(
        "requests.Session.request",
        return_value=mocker.Mock(
            status_code=200,
            headers={},
            text=json.dumps(
                {
                    "access_token": "a",
                    "refresh_token": "b",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                }
            ),
        ),
    )
    consent_redirect = admin_client.get(reverse("yt_tokens"), secure=True)
    consent_params = parse_qs(urlparse(consent_redirect.url).query)

    response = admin_client.get(f"{reverse('yt_tokens')}?code=abcdef", secure=True)

    assert response.json() == {"YT_ACCESS_TOKEN": "a", "YT_REFRESH_TOKEN": "b"}
    token_params = token_request.call_args.kwargs["data"]
    assert token_params["code"] == "abcdef"
    digest = hashlib.sha256(token_params["code_verifier"].encode()).digest()
    assert consent_params["code_challenge_method"] == ["S256"]
    assert consent_params["code_challenge"] == [
        urlsafe_b64encode(digest).decode().rstrip("=")
    ]


def test_youtube_token_callback_without_verifier(mocker, admin_client):
    """A callback with no verifier in the session should say how to start again"""
    token_request = mocker.patch("requests.Session.request")

    response = admin_client.get(f"{reverse('yt_tokens')}?code=abcdef", secure=True)

    assert response.status_code == HTTP_400_BAD_REQUEST
    assert reverse("yt_tokens") in response.json()[0]
    token_request.assert_not_called()


def test_youtube_token_admins_only(drf_client):
    """A non-admin user should get a 403"""
    drf_client.force_login(UserFactory.create())
    response = drf_client.get(reverse("yt_tokens"), follow=True)
    assert response.status_code == 403
