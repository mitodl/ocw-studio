"""Test for videos.api"""

import json
from os import path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from gdrive_sync.factories import DriveFileFactory
from videos.api import (
    create_media_convert_job,
    prepare_video_download_file,
    process_video_outputs,
    update_video_job,
)
from videos.conftest import TEST_VIDEOS_WEBHOOK_PATH
from videos.constants import (
    DESTINATION_ARCHIVE,
    DESTINATION_YOUTUBE,
    VideoFileStatus,
    VideoJobStatus,
    VideoStatus,
)
from videos.factories import VideoFactory, VideoFileFactory, VideoJobFactory
from videos.models import VideoFile, VideoJob
from websites.constants import CONTENT_TYPE_RESOURCE
from websites.factories import WebsiteContentFactory

pytestmark = pytest.mark.django_db


def test_create_media_convert_job(settings, mocker):
    """create_media_convert_job should send a request to MediaConvert, create a VideoJob object"""
    queue_name = "test_queue"
    settings.VIDEO_TRANSCODE_QUEUE = queue_name
    mock_boto = mocker.patch("mitol.transcoding.api.boto3")
    job_id = "abcd123-gh564"
    mock_boto.client.return_value.create_job.return_value = {"Job": {"Id": job_id}}
    video = VideoFactory.create(status=VideoStatus.CREATED)
    create_media_convert_job(video)
    mock_boto.client.return_value.create_job.assert_called_once()
    call_kwargs = mock_boto.client.return_value.create_job.call_args_list[0][1]
    assert call_kwargs["Role"] == (
        f"arn:aws:iam::{settings.AWS_ACCOUNT_ID}:role/{settings.AWS_ROLE_NAME}"
    )
    assert call_kwargs["Queue"] == (
        f"arn:aws:mediaconvert:{settings.AWS_REGION}:{settings.AWS_ACCOUNT_ID}:queues/{queue_name}"
    )
    assert call_kwargs["UserMetadata"]["filter"] == queue_name
    destination = call_kwargs["Settings"]["OutputGroups"][0]["OutputGroupSettings"][
        "FileGroupSettings"
    ]["Destination"]
    assert destination.endswith(
        path.splitext(video.source_key.split("/")[-1])[0]  # noqa: PTH122
    )
    assert VideoJob.objects.filter(job_id=job_id, video=video).count() == 1
    video.refresh_from_db()
    assert video.status == VideoStatus.TRANSCODING


def test_process_video_outputs(mocker):
    """Based on transcoder output, three new video files should be created"""
    mock_prepare_download = mocker.patch("videos.api.prepare_video_download_file")
    video = VideoFactory.create()
    with open(  # noqa: PTH123
        f"{TEST_VIDEOS_WEBHOOK_PATH}/cloudwatch_sns_complete.json",
        encoding="utf-8",
    ) as infile:
        outputs = json.loads(infile.read())["detail"]["outputGroupDetails"]
        process_video_outputs(video, outputs)
        assert video.videofiles.count() == 3
        mock_prepare_download.assert_called_once_with(video)
        youtube_video = VideoFile.objects.get(
            video=video, destination=DESTINATION_YOUTUBE
        )
        assert "_youtube." in youtube_video.s3_key
        assert youtube_video.status == VideoFileStatus.CREATED
        assert youtube_video.destination_status is None
        assert youtube_video.destination_id is None
        for videofile in VideoFile.objects.filter(
            video=video, destination=DESTINATION_ARCHIVE
        ):
            assert "_youtube." not in videofile.s3_key


@pytest.fixture
def transcoded_video(settings, storage):
    """Create a video, its resource, and the three archive files made from it"""
    content = WebsiteContentFactory.create(type=CONTENT_TYPE_RESOURCE)
    video = VideoFactory.create(website=content.website)
    DriveFileFactory.create(website=video.website, video=video, resource=content)
    folder = f"{settings.VIDEO_S3_TRANSCODE_PREFIX}/fakejobid/{video.website.name}"
    for name in (
        "my_video_youtube.mp4",
        "my_video__360p_16_9.mp4",
        "my_video_360p_4_3.mp4",
    ):
        key = f"{folder}/{name}"
        VideoFileFactory.create(
            video=video, s3_key=key, destination=DESTINATION_ARCHIVE
        )
        storage.put(key, name.encode())
    return SimpleNamespace(video=video, content=content, folder=folder)


def test_prepare_video_download_file(transcoded_video, storage):
    """The downloadable file should move to the site's path and be set on the resource"""
    video, content = transcoded_video.video, transcoded_video.content
    old_key = f"{transcoded_video.folder}/my_video__360p_16_9.mp4"
    new_key = f"{video.website.s3_path}/my_video__360p_16_9.mp4"
    video_file = video.videofiles.get(s3_key=old_key)
    other_keys = storage.keys() - {old_key}

    prepare_video_download_file(video)

    content.refresh_from_db()
    video_file.refresh_from_db()
    assert storage.keys() == {*other_keys, new_key}
    assert storage.read(new_key) == b"my_video__360p_16_9.mp4"
    assert video_file.s3_key == content.file.name == new_key
    assert content.metadata["file_size"] == len(b"my_video__360p_16_9.mp4")


def test_prepare_video_download_file_without_a_size(
    transcoded_video, storage, s3_requests
):
    """A failed size lookup should not lose the moved file"""
    video, content = transcoded_video.video, transcoded_video.content
    new_key = f"{video.website.s3_path}/my_video__360p_16_9.mp4"
    s3_requests.refuse("HeadObject", key=new_key, code="403")

    prepare_video_download_file(video)

    content.refresh_from_db()
    assert storage.read(new_key) == b"my_video__360p_16_9.mp4"
    assert content.file.name == new_key
    assert "file_size" not in content.metadata


def test_prepare_video_download_file_when_the_move_fails(
    transcoded_video, storage, s3_requests
):
    """A failed move should be raised, with the file and its key left as they were"""
    video, content = transcoded_video.video, transcoded_video.content
    old_keys = set(video.videofiles.values_list("s3_key", flat=True))
    contents = storage.contents()
    s3_requests.refuse("CopyObject")

    with pytest.raises(ClientError):
        prepare_video_download_file(video)

    content.refresh_from_db()
    assert storage.contents() == contents
    assert set(video.videofiles.values_list("s3_key", flat=True)) == old_keys
    assert content.file.name == ""


def test_prepare_video_download_file_without_a_match(storage, s3_requests):
    """Nothing should move when no file is the downloadable one"""
    content = WebsiteContentFactory.create(type=CONTENT_TYPE_RESOURCE)
    video = VideoFactory.create(website=content.website)
    DriveFileFactory.create(website=video.website, video=video, resource=content)

    prepare_video_download_file(video)

    content.refresh_from_db()
    assert content.file.name == ""
    assert s3_requests.copies == []


@pytest.mark.parametrize("raises_exception", [True, False])
def test_update_video_job_success(mocker, raises_exception):
    """The video job should be updated as expected if the transcode job succeeded"""
    mock_process_outputs = mocker.patch(
        "videos.api.process_video_outputs",
        side_effect=(ValueError() if raises_exception else None),
    )
    mock_log = mocker.patch("videos.api.log.exception")
    video_job = VideoJobFactory.create(status=VideoJobStatus.CREATED)
    mock_job = mocker.patch("videos.api.VideoJob.objects.get")
    mock_job.return_value = video_job
    with open(  # noqa: PTH123
        f"{TEST_VIDEOS_WEBHOOK_PATH}/cloudwatch_sns_complete.json",
        encoding="utf-8",
    ) as infile:
        data = json.loads(infile.read())["detail"]
    update_video_job(data)
    mock_process_outputs.assert_called_once()
    video_job.refresh_from_db()
    assert video_job.job_output == data
    assert video_job.status == VideoJobStatus.COMPLETE
    assert mock_log.call_count == (1 if raises_exception else 0)


def test_update_video_job_error(mocker):
    """The video job should be updated as expected if the transcode job failed"""
    mock_log = mocker.patch("videos.api.log.error")
    video_job = VideoJobFactory.create(video__status=VideoStatus.TRANSCODING)
    mock_job = mocker.patch("videos.api.VideoJob.objects.get")
    mock_job.return_value = video_job
    with open(  # noqa: PTH123
        f"{TEST_VIDEOS_WEBHOOK_PATH}/cloudwatch_sns_error.json", encoding="utf-8"
    ) as infile:
        data = json.loads(infile.read())["detail"]
    update_video_job(data)
    video_job.refresh_from_db()
    assert video_job.job_output == data
    assert video_job.error_code == str(data.get("errorCode"))
    assert video_job.error_message == data.get("errorMessage")
    assert video_job.status == VideoJobStatus.FAILED
    assert video_job.video.status == VideoStatus.FAILED
    mock_log.assert_called_once()
