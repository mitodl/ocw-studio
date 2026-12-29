"""Tests for clear_webvtt_files"""

import pytest
from botocore.exceptions import ClientError
from django.core.management import call_command

from videos.factories import VideoFactory
from websites.constants import CONTENT_TYPE_RESOURCE, RESOURCE_TYPE_VIDEO
from websites.factories import WebsiteContentFactory

pytestmark = pytest.mark.django_db


def _video_with_captions(key):
    """Create a video with a caption file, and its resource"""
    video = VideoFactory.create(webvtt_transcript_file=key)
    resource = WebsiteContentFactory.create(
        website=video.website,
        type=CONTENT_TYPE_RESOURCE,
        metadata={
            "resourcetype": RESOURCE_TYPE_VIDEO,
            "video_files": {
                "video_captions_resources": {
                    "content": ["captions-id"],
                    "website": video.website.name,
                }
            },
        },
    )
    return video, resource


def test_clear_webvtt_files_refused_delete(storage, s3_requests):
    """A file that S3 will not delete should stay linked to its video"""
    key = "courses/a/lecture_transcript_webvtt"
    video, _ = _video_with_captions(key)
    storage.put(key)
    s3_requests.refuse("DeleteObject")

    with pytest.raises(ClientError):
        call_command("clear_webvtt_files")

    video.refresh_from_db()
    assert video.webvtt_transcript_file.name == key


def test_clear_webvtt_files(storage):
    """Only caption files without an extension should be deleted and unlinked"""
    old_key = "courses/a/lecture_transcript_webvtt"
    good_key = "courses/b/lecture_transcript.webvtt"
    old_video, old_resource = _video_with_captions(old_key)
    good_video, good_resource = _video_with_captions(good_key)
    storage.put(old_key)
    storage.put(good_key)

    call_command("clear_webvtt_files")

    for item in (old_video, old_resource, good_video, good_resource):
        item.refresh_from_db()
    assert storage.keys() == {good_key}
    assert not old_video.webvtt_transcript_file
    assert good_video.webvtt_transcript_file.name == good_key
    assert old_resource.metadata["video_files"]["video_captions_resources"] == {
        "content": [],
        "website": old_video.website.name,
    }
    assert good_resource.metadata["video_files"]["video_captions_resources"][
        "content"
    ] == ["captions-id"]
